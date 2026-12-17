//! ramp-router-agent: the Ramp Router background agent, run by launchd, systemd or Task Scheduler.
//!
//!   ramp-router-agent [serve]
//!       [--sync-ramp <ramp> --sync-env-file <file> --sync-manifest <file> --sync-opt-out <file>
//!        --sync-interval <seconds> --sync-log <file>]
//!       [--port 47317 --settings <file> --log <file> [--shadow]]
//!
//! The --sync-* options keep Router setups fresh; --port also serves repository tagging.
//! On Windows, --agent-log names the file for the agent's own output (Task Scheduler has no
//! StandardErrorPath), --extra-ca-files carries RAMP_ROUTER_EXTRA_CA_FILES (a task has no
//! environment), and the program never opens a window: it is built for the Windows subsystem.

// A console program started by Task Scheduler opens a console window; this one has none.
#![cfg_attr(windows, windows_subsystem = "windows")]

use rrh::proxy::{self, Server};
use rrh::sync::{self, Scheduler};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

fn arg(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned()
}

/// systemd doesn't guarantee descriptor ordering across socket units.
#[cfg(unix)]
fn inherited_listeners() -> Vec<std::net::TcpListener> {
    use std::os::fd::FromRawFd;
    let mut sockets = Vec::new();
    if std::env::var("LISTEN_PID").ok().and_then(|p| p.parse::<u32>().ok()) == Some(std::process::id())
    {
        let count = std::env::var("LISTEN_FDS").ok().and_then(|n| n.parse::<i32>().ok()).unwrap_or(0);
        for fd in 3..3 + count.clamp(0, 2) {
            sockets.push(unsafe { std::net::TcpListener::from_raw_fd(fd) });
        }
        return sockets;
    }
    #[cfg(target_os = "macos")]
    {
        extern "C" {
            fn launch_activate_socket(name: *const libc::c_char, fds: *mut *mut libc::c_int, cnt: *mut libc::size_t) -> libc::c_int;
        }
        if std::env::var("XPC_SERVICE_NAME").map(|n| n == "com.ramp.router").unwrap_or(false) {
            for name in [c"Listeners", c"CodexHTTPS"] {
                let mut fds: *mut libc::c_int = std::ptr::null_mut();
                let mut cnt: libc::size_t = 0;
                let rc = unsafe { launch_activate_socket(name.as_ptr(), &mut fds, &mut cnt) };
                if rc == 0 && !fds.is_null() {
                    for &fd in unsafe { std::slice::from_raw_parts(fds, cnt) } {
                        sockets.push(unsafe { std::net::TcpListener::from_raw_fd(fd) });
                    }
                    unsafe { libc::free(fds as *mut libc::c_void) };
                }
            }
        }
    }
    sockets
}

/// Task Scheduler hands over no socket.
#[cfg(windows)]
fn inherited_listeners() -> Vec<std::net::TcpListener> {
    Vec::new()
}

/// 127.0.0.1:port with SO_REUSEADDR and a 1024-connection backlog (std's default is 128).
#[cfg(unix)]
fn bind(port: u16) -> std::io::Result<std::net::TcpListener> {
    use std::os::fd::FromRawFd;
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        if fd < 0 {
            return Err(std::io::Error::last_os_error());
        }
        let listener = std::net::TcpListener::from_raw_fd(fd); // closes fd on error paths
        let one: libc::c_int = 1;
        libc::setsockopt(fd, libc::SOL_SOCKET, libc::SO_REUSEADDR, &one as *const _ as *const libc::c_void, std::mem::size_of_val(&one) as libc::socklen_t);
        let mut addr: libc::sockaddr_in = std::mem::zeroed();
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = port.to_be();
        addr.sin_addr.s_addr = u32::from_be_bytes([127, 0, 0, 1]).to_be();
        #[cfg(target_os = "macos")]
        {
            addr.sin_len = std::mem::size_of::<libc::sockaddr_in>() as u8;
        }
        if libc::bind(fd, &addr as *const _ as *const libc::sockaddr, std::mem::size_of_val(&addr) as libc::socklen_t) != 0 || libc::listen(fd, 1024) != 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(listener)
    }
}

#[cfg(windows)]
use rrh::win::bind;

fn scheduler(args: &[String]) -> Option<Arc<Scheduler>> {
    let manifest = arg(args, "--sync-manifest")?;
    let need = |name: &str| {
        arg(args, name).map(PathBuf::from).unwrap_or_else(|| {
            eprintln!("ramp-router-agent: --sync-manifest needs {name}");
            std::process::exit(2);
        })
    };
    Some(Scheduler::new(sync::Config {
        ramp: need("--sync-ramp"),
        env_file: need("--sync-env-file"),
        manifest: PathBuf::from(manifest),
        opt_out: need("--sync-opt-out"),
        interval: Duration::from_secs(arg(args, "--sync-interval").and_then(|s| s.parse().ok()).filter(|&s: &u64| s >= 60).unwrap_or(300)),
        log: arg(args, "--sync-log").map(PathBuf::from),
    }))
}

/// Bound graceful drain under launchd's 20s ExitTimeOut (systemd defaults to 90s).
const DRAIN_TIMEOUT: Duration = Duration::from_secs(15);

#[cfg(unix)]
fn spawn_signal_handler(tx: tokio::sync::watch::Sender<bool>) {
    tokio::spawn(async move {
        let mut sigterm = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).ok();
        let mut sigint = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt()).ok();
        match (sigterm.as_mut(), sigint.as_mut()) {
            (Some(t), Some(i)) => {
                tokio::select! {
                    _ = t.recv() => {}
                    _ = i.recv() => {}
                }
            }
            (Some(t), None) => { let _ = t.recv().await; }
            (None, Some(i)) => { let _ = i.recv().await; }
            (None, None) => return,
        }
        let _ = tx.send(true);
    });
}

async fn serve(args: Vec<String>) {
    let (shutdown_tx, mut shutdown_rx) = tokio::sync::watch::channel(false);
    #[cfg(unix)]
    spawn_signal_handler(shutdown_tx.clone());
    let scheduler = scheduler(&args);
    if let Some(s) = &scheduler {
        s.set_shutdown(shutdown_tx.clone());
        tokio::spawn(s.clone().run());
    }
    let Some(port) = arg(&args, "--port").and_then(|p| p.parse::<u16>().ok()) else {
        if scheduler.is_none() {
            eprintln!("ramp-router-agent: nothing to do: pass --sync-manifest and/or --port (see --help)");
            std::process::exit(2);
        }
        // background sync only: no listener
        let _ = shutdown_rx.wait_for(|&v| v).await;
        return;
    };
    let log = arg(&args, "--log").map(PathBuf::from);
    if let Some(l) = &log {
        if let Some(parent) = l.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    let settings = arg(&args, "--settings").map(PathBuf::from);
    let version = arg(&args, "--reported-version").or_else(|| std::env::var("RAMP_CLI_VERSION").ok()).unwrap_or_else(|| rrh::version::release().to_string());
    // launchd hands over an unbound socket when another program held the port at load.
    let mut inherited = None;
    let mut gateway = None;
    for socket in inherited_listeners() {
        let Ok(addr) = socket.local_addr() else { continue };
        if addr.ip() != std::net::Ipv4Addr::LOCALHOST || addr.port() == 0 { continue; }
        if addr.port() == port {
            inherited = Some(Ok(socket));
        } else if socket.set_nonblocking(true).is_ok() {
            gateway = tokio::net::TcpListener::from_std(socket).ok();
        }
    }
    let mut down = false;
    // Windows: Task Scheduler's End returns before the previous agent has exited and released
    // the port, so a restart's first binds can fail for a moment; keep trying briefly before
    // treating the listener as down. (launchd and systemd hand over their own socket.)
    #[cfg(windows)]
    for _ in 0..100 {
        match bind(port) {
            Err(e) if e.kind() == std::io::ErrorKind::AddrInUse => tokio::time::sleep(Duration::from_millis(100)).await,
            result => {
                inherited = Some(result);
                break;
            }
        }
    }
    let std_listener = loop {
        match inherited.take().unwrap_or_else(|| bind(port)) {
            Ok(l) => break l,
            Err(e) => {
                let Some(s) = &scheduler else {
                    eprintln!("ramp-router-agent: cannot listen on 127.0.0.1:{port}: {e}");
                    std::process::exit(98);
                };
                if !down {
                    eprintln!("ramp-router-agent: cannot listen on 127.0.0.1:{port}: {e}; retrying each sync interval");
                    down = true;
                }
                // Keep syncing, and have ramp point coding agents at Router directly. Asked on
                // every retry: a run that found the sync lock busy reconciled nothing.
                s.refresh_now("listener_down");
                tokio::select! {
                    _ = tokio::time::sleep(s.interval()) => {}
                    _ = shutdown_rx.wait_for(|&v| v) => return,
                }
            }
        }
    };
    std_listener.set_nonblocking(true).expect("nonblocking");
    let local_port = std_listener.local_addr().map(|a| a.port()).unwrap_or(port);
    let listener = tokio::net::TcpListener::from_std(std_listener).expect("listener");
    if args.iter().any(|a| a == "--shadow") {
        std::env::set_var("RRH_SHADOW", "1");
    }
    if let Some(s) = &settings {
        tokio::spawn(rrh::cursor::run(s.clone()));
    }
    if let Some(s) = &scheduler {
        // Moves coding agents back to the listener if a down one sent them direct.
        s.refresh_now("listener_up");
    }
    let server = Server::new(local_port, log, settings, version, scheduler);
    println!("ready");
    proxy::serve_listener(listener, gateway, server, shutdown_rx, DRAIN_TIMEOUT).await;
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args == ["--issue-codex-tls"] {
        use std::io::IsTerminal;
        if std::io::stdout().is_terminal() {
            std::process::exit(2);
        }
        println!("{}", rrh::codex_tls::issue().expect("generate local Codex identity"));
        return;
    }
    #[cfg(windows)]
    {
        if args.iter().any(|a| matches!(a.as_str(), "--help" | "-h" | "--version" | "-V")) {
            rrh::win::attach_parent_console();
        } else if let Some(log) = arg(&args, "--agent-log") {
            rrh::win::redirect_output(std::path::Path::new(&log));
        }
        // A task has no environment of its own, so the CA bundles launchd and systemd pass in
        // RAMP_ROUTER_EXTRA_CA_FILES come as an argument. Set before any other thread starts.
        if let Some(files) = arg(&args, "--extra-ca-files") {
            std::env::set_var(rrh::tls::EXTRA_CA_ENV, files);
        }
    }
    if args.iter().any(|a| a == "--help" || a == "-h") {
        println!("usage: ramp-router-agent [serve] [--sync-ramp <ramp> --sync-env-file <file> --sync-manifest <file> --sync-opt-out <file> [--sync-interval <seconds>] [--sync-log <file>]] [--port <port> [--settings <file>] [--log <file>] [--shadow]]\n       ramp-router-agent --version");
        return;
    }
    if args.iter().any(|a| a == "--version" || a == "-V") {
        println!("ramp-router-agent {}", rrh::version::release());
        return;
    }
    // --build identifies the binary in the service definition (so updates reload it); unused here.
    const OPTIONS: [&str; 14] = ["--agent-log", "--build", "--extra-ca-files", "--port", "--settings", "--log", "--reported-version", "--shadow", "--sync-ramp", "--sync-env-file", "--sync-manifest", "--sync-opt-out", "--sync-interval", "--sync-log"];
    if let Some(bad) = args.iter().find(|a| a.starts_with("--") && !OPTIONS.contains(&a.as_str())) {
        eprintln!("ramp-router-agent: unknown option {bad} (see --help)");
        std::process::exit(2);
    }
    let threads: usize = std::env::var("RRH_THREADS").ok().and_then(|t| t.parse().ok()).unwrap_or(2);
    tokio::runtime::Builder::new_multi_thread().worker_threads(threads).max_blocking_threads(4).enable_all().build().expect("runtime").block_on(serve(args));
}
