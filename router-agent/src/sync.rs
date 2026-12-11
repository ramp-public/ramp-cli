//! Keeps Router setups fresh: every few minutes (and when agent activity suggests a new
//! session), ask Router whether anything changed, and run `ramp router sync --scheduled` only
//! when it did or a refresh is due.
//!
//! `ramp` owns everything about what a refresh writes. After each scheduled sync it writes a
//! manifest (mode 0600) naming the version requests to make, their headers, the parts of the
//! version it last applied, and when a refresh is due regardless. This module only makes those
//! requests and compares; any doubt resolves toward running `ramp`, which re-checks itself.

use bytes::Bytes;
use http_body_util::{BodyExt, Empty};
use hyper::{Request, StatusCode};
use hyper_util::client::legacy::{connect::HttpConnector, Client};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const REQUEST_TIMEOUT: Duration = Duration::from_secs(5);
const CHANGE_RETRY_SECONDS: f64 = 60.0 * 60.0;

#[derive(Default)]
struct ChangeRetries {
    /// Per-check answers and attempt times, not manifest write times. Only a
    /// matching expected value acknowledges a change; a failed Python recheck
    /// may rewrite the manifest without applying anything.
    attempts: HashMap<String, (String, f64)>,
}

impl ChangeRetries {
    fn should_refresh(&mut self, key: String, value: String, t: f64) -> bool {
        if let Some((previous, at)) = self.attempts.get(&key) {
            if previous == &value && t - at < CHANGE_RETRY_SECONDS {
                return false;
            }
        }
        self.attempts.insert(key, (value, t));
        true
    }

    fn acknowledge(&mut self, key: &str) {
        self.attempts.remove(key);
    }
}
/// Seconds before a close-triggered pass runs again for the same processes. A
/// pass that ran rewrites the manifest without them, so they are still listed
/// only when it never ran (another sync held the lock, say).
const WAIT_RETRY_SECONDS: f64 = 60.0;

/// When a close-triggered pass last ran for each process set.
#[derive(Default)]
struct WaitPasses {
    ran: HashMap<(&'static str, Vec<i32>), f64>,
}

impl WaitPasses {
    fn due(&self, key: &'static str, wait: &[i32], t: f64) -> bool {
        self.ran.get(&(key, wait.to_vec())).is_none_or(|at| t - at >= WAIT_RETRY_SECONDS)
    }

    fn should_run(&mut self, key: &'static str, wait: Vec<i32>, t: f64) -> bool {
        if !self.due(key, &wait, t) {
            return false;
        }
        self.ran.insert((key, wait), t);
        true
    }
}

/// Passes that wait for an app to close: the manifest's process list, and the refresh reason.
const WAITS: [(&str, &str); 2] = [("cowork_wait_pids", "cowork"), ("cursor_wait_pids", "cursor")];
/// How often, in seconds, a waiting pass looks at its app's processes.
const WAIT_POLL: f64 = 5.0;

fn wait_pids(manifest: &Value, key: &str) -> Vec<i32> {
    manifest.get(key).and_then(Value::as_array).into_iter().flatten().filter_map(Value::as_i64).filter_map(|p| i32::try_from(p).ok()).filter(|&p| p > 0).collect()
}

/// Whether every recorded process has exited.
fn all_gone(pids: &[i32]) -> bool {
    !pids.is_empty() && pids.iter().all(|&p| process_gone(p))
}

/// Activity checks: a new session at most this often, any model request at most every ACTIVE.
const NEW_SESSION_MIN_GAP: f64 = 30.0;
const ACTIVE_MIN_GAP: f64 = 120.0;

#[derive(Clone, Debug)]
pub struct Config {
    /// The `ramp` executable that runs the refresh.
    pub ramp: PathBuf,
    pub env_file: PathBuf,
    pub manifest: PathBuf,
    /// Present when the user opted out of background sync: no checks, no refresh.
    pub opt_out: PathBuf,
    pub interval: Duration,
    /// Where the refresh's output goes.
    pub log: Option<PathBuf>,
}

/// What one check decided.
#[derive(Debug, PartialEq, Eq)]
pub enum Decision {
    /// Nothing changed and nothing is due.
    Idle,
    /// Run `ramp router sync --scheduled`, for this reason.
    Refresh(&'static str),
    Skipped(&'static str),
}

type HttpsClient = Client<hyper_rustls::HttpsConnector<HttpConnector>, Empty<Bytes>>;

pub struct Scheduler {
    cfg: Config,
    client: HttpsClient,
    last_check: Mutex<f64>,
    running: AtomicBool,
    checking: AtomicBool,
    changes: Mutex<ChangeRetries>,
    sessions: Mutex<HashSet<String>>,
    wake: tokio::sync::Notify,
    /// Process sets a waiting pass ran for, so one that fails runs again only
    /// if its sync never ran, not every poll.
    acted: Mutex<WaitPasses>,
    shutdown: Mutex<Option<tokio::sync::watch::Sender<bool>>>,
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

impl Scheduler {
    pub fn new(cfg: Config) -> Arc<Scheduler> {
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut http = HttpConnector::new();
        http.enforce_http(false);
        http.set_connect_timeout(Some(REQUEST_TIMEOUT));
        let https = hyper_rustls::HttpsConnectorBuilder::new().with_tls_config(crate::tls::client_config()).https_or_http().enable_all_versions().wrap_connector(http);
        let client = Client::builder(hyper_util::rt::TokioExecutor::new())
            .pool_idle_timeout(Duration::from_secs(90))
            .pool_timer(hyper_util::rt::TokioTimer::new())
            .build(https);
        Arc::new(Scheduler {
            cfg,
            client,
            last_check: Mutex::new(0.0),
            running: AtomicBool::new(false),
            checking: AtomicBool::new(false),
            changes: Mutex::new(ChangeRetries::default()),
            sessions: Mutex::new(HashSet::new()),
            wake: tokio::sync::Notify::new(),
            acted: Mutex::new(WaitPasses::default()),
            shutdown: Mutex::new(None),
        })
    }

    /// A model request went through the proxy. A session not seen before (a harness just
    /// started) asks for a check soon; ongoing activity at most every couple of minutes.
    pub fn activity(&self, session: Option<&str>) {
        let new_session = session.is_some_and(|s| {
            let mut seen = self.sessions.lock().unwrap();
            if seen.len() > 4096 {
                seen.clear();
            }
            seen.insert(s.to_string())
        });
        let since = now() - *self.last_check.lock().unwrap();
        if (new_session && since >= NEW_SESSION_MIN_GAP) || since >= ACTIVE_MIN_GAP {
            self.wake.notify_one();
        }
    }

    /// Runs forever: a check at start, then whenever the interval has passed on the wall clock
    /// (so a machine that slept checks as soon as it wakes), or activity asks for one. While a
    /// pass waits for an app to close, its processes are looked at every WAIT_POLL seconds.
    pub async fn run(self: Arc<Self>) {
        loop {
            let since = now() - *self.last_check.lock().unwrap();
            let waiting = self.waiting();
            let due = since >= self.cfg.interval.as_secs_f64() || (waiting == Some(true) && since >= WAIT_POLL);
            let pause = if due { 0 } else if waiting.is_some() { WAIT_POLL as u64 } else { 60 };
            let woken = tokio::select! {
                _ = self.wake.notified() => true,
                _ = tokio::time::sleep(Duration::from_secs(pause)) => false,
            };
            if due || woken {
                self.clone().check_and_refresh().await;
            }
        }
    }

    pub async fn check_and_refresh(self: Arc<Self>) {
        if self.checking.swap(true, Ordering::AcqRel) {
            return;
        }
        *self.last_check.lock().unwrap() = now();
        let decision = self.decide().await;
        if let Decision::Refresh(reason) = decision {
            self.spawn_refresh(reason);
        }
        self.checking.store(false, Ordering::Release);
    }

    /// None when no pass waits for an app to close; else whether one's processes are all gone.
    fn waiting(&self) -> Option<bool> {
        let manifest = std::fs::read(&self.cfg.manifest).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok())?;
        let mut waiting = None;
        let t = now();
        for (key, _) in WAITS {
            let wait = wait_pids(&manifest, key);
            if !wait.is_empty() {
                let ready = all_gone(&wait) && self.acted.lock().unwrap().due(key, &wait, t);
                waiting = Some(waiting == Some(true) || ready);
            }
        }
        waiting
    }

    pub async fn decide(&self) -> Decision {
        if self.cfg.opt_out.exists() {
            return Decision::Skipped("opted_out");
        }
        if self.running.load(Ordering::Acquire) {
            return Decision::Skipped("refresh_running");
        }
        let manifest = match std::fs::read(&self.cfg.manifest).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok()) {
            Some(m) => m,
            // never written (fresh install, or a setup just changed): ramp writes it
            None => return Decision::Refresh("no_manifest"),
        };
        let t = now();
        // A Cowork pass waits for Claude Desktop to close, and a change to
        // Cursor's model list for Cursor to close: run it once every process
        // ramp recorded is gone, once per set of processes unless its sync
        // never ran.
        for (key, reason) in WAITS {
            let wait = wait_pids(&manifest, key);
            if all_gone(&wait) && self.acted.lock().unwrap().should_run(key, wait, t) {
                return Decision::Refresh(reason);
            }
        }
        if manifest.get("due_at").and_then(Value::as_f64).is_none_or(|d| t >= d) {
            return Decision::Refresh("due");
        }
        let unsupported_due = manifest.get("unsupported_due_at").and_then(Value::as_f64).is_none_or(|d| t >= d);
        for conn in manifest.get("connections").and_then(Value::as_array).into_iter().flatten() {
            if conn.get("skip_until").and_then(Value::as_f64).is_some_and(|s| t < s) {
                continue; // a key Router rejected recently
            }
            let expected: Option<Vec<&str>> = conn.get("expected").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).collect());
            let headers = conn.get("headers").and_then(Value::as_object);
            let mut includes_settings = false;
            for (i, check) in conn.get("checks").and_then(Value::as_array).into_iter().flatten().enumerate() {
                let (Some(url), Some(kind)) = (check.get("url").and_then(Value::as_str), check.get("kind").and_then(Value::as_str)) else { continue };
                // Keep legacy checks in the manifest for older Routers and for
                // settings reads Python could not complete during a refresh.
                if kind == "defaults" && includes_settings && expected.as_ref().and_then(|e| e.get(i)).is_some_and(|v| *v != "?" && *v != "none") {
                    continue;
                }
                let outcome = self.fetch(url, headers).await;
                let value = match (kind, outcome) {
                    (_, Outcome::Revoked) if i == 0 => return Decision::Refresh("key_rejected"),
                    ("sync", Outcome::Unsupported) => {
                        if unsupported_due {
                            return Decision::Refresh("unsupported_router");
                        }
                        break;
                    }
                    ("sync", Outcome::Ok(body)) => {
                        includes_settings = body.get("includes_coding_agent_settings") == Some(&Value::Bool(true));
                        match body.get("version").and_then(Value::as_str) {
                            Some(v) => v.to_string(),
                            None => break, // an unreadable answer is an outage: decide nothing
                        }
                    },
                    ("defaults", Outcome::Unsupported) => "none".to_string(),
                    ("defaults", Outcome::Ok(body)) => match defaults_digest(&body) {
                        Some(d) => d,
                        None => continue,
                    },
                    // the sync check failing decides nothing for this key; a failed defaults
                    // check keeps the part ramp recorded
                    (_, _) if i == 0 => break,
                    _ => continue,
                };
                // Include the connection's headers: two keys at one URL can
                // expose different model catalogs and must retry independently.
                let key = format!("{url}\n{}", conn.get("headers").unwrap_or(&Value::Null));
                match &expected {
                    Some(e) if e.get(i) == Some(&value.as_str()) => {
                        self.changes.lock().unwrap().acknowledge(&key);
                    }
                    _ => {
                        if self.changes.lock().unwrap().should_refresh(key, value, t) {
                            return Decision::Refresh("changed");
                        }
                    }
                }
            }
        }
        Decision::Idle
    }

    async fn fetch(&self, url: &str, headers: Option<&serde_json::Map<String, Value>>) -> Outcome {
        let mut req = Request::get(url);
        for (k, v) in headers.into_iter().flatten() {
            if let Some(v) = v.as_str() {
                req = req.header(k.as_str(), v);
            }
        }
        let Ok(req) = req.body(Empty::<Bytes>::new()) else { return Outcome::Unavailable };
        let fut = async {
            let resp = self.client.request(req).await.ok()?;
            let status = resp.status();
            let body = resp.into_body().collect().await.ok()?.to_bytes();
            Some((status, body))
        };
        match tokio::time::timeout(REQUEST_TIMEOUT, fut).await {
            Ok(Some((status, body))) => classify(status, &body),
            _ => Outcome::Unavailable,
        }
    }

    pub fn interval(&self) -> Duration {
        self.cfg.interval
    }

    /// Register the server's graceful-shutdown trigger (used on Windows after a CLI update).
    pub fn set_shutdown(&self, tx: tokio::sync::watch::Sender<bool>) {
        *self.shutdown.lock().unwrap() = Some(tx);
    }

    /// Run `ramp router sync --scheduled` now, unless the user opted out.
    pub fn refresh_now(self: &Arc<Self>, reason: &'static str) {
        if !self.cfg.opt_out.exists() {
            self.spawn_refresh(reason);
        }
    }

    fn spawn_refresh(self: &Arc<Self>, reason: &'static str) {
        if self.running.swap(true, Ordering::AcqRel) {
            return;
        }
        let this = self.clone();
        std::thread::spawn(move || {
            let status = this.run_ramp();
            this.log(&format!("scheduled refresh ({reason}) exited: {status}"));
            this.running.store(false, Ordering::Release);
            #[cfg(windows)]
            if this.take_restart_marker() {
                this.log("restarting after CLI update");
                if let Some(tx) = this.shutdown.lock().unwrap().as_ref() {
                    let _ = tx.send(true);
                } else {
                    std::process::exit(0);
                }
            }
        });
    }

    fn run_ramp(&self) -> String {
        let log = self.cfg.log.as_ref().and_then(|p| std::fs::OpenOptions::new().create(true).append(true).open(p).ok());
        let mut cmd = std::process::Command::new(&self.cfg.ramp);
        cmd.args(["router", "sync", "--scheduled", "--env-file"]).arg(&self.cfg.env_file);
        cmd.stdin(std::process::Stdio::null());
        match log.and_then(|l| Some((l.try_clone().ok()?, l))) {
            Some((out, err)) => {
                cmd.stdout(out).stderr(err);
            }
            None => {
                cmd.stdout(std::process::Stdio::null()).stderr(std::process::Stdio::null());
            }
        }
        match spawn_detached(&mut cmd).and_then(|mut child| child.wait()) {
            Ok(s) => s.to_string(),
            Err(e) => format!("could not start {}: {e}", self.cfg.ramp.display()),
        }
    }

    /// Consume the restart marker written by a Windows background CLI update.
    ///
    /// Task Scheduler's 1-minute repetition restarts the agent on the new binary
    /// after this process exits, avoiding `schtasks /End` killing the updater
    /// when Windows denies job breakaway.
    #[cfg_attr(not(windows), allow(dead_code))]
    fn take_restart_marker(&self) -> bool {
        let Some(dir) = self.cfg.opt_out.parent() else { return false };
        let marker = dir.join("router-agent-restart");
        std::fs::remove_file(&marker).is_ok()
    }

    fn log(&self, line: &str) {
        if let Some(p) = &self.cfg.log {
            if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(p) {
                use std::io::Write;
                let _ = writeln!(f, "{} ramp-router-agent: {line}", crate::log::timestamp());
            }
        }
    }
}

/// Its own session, so restarting the agent never stops a refresh mid-write; and low
/// priority, since the agent itself may be serving requests at normal priority.
#[cfg(unix)]
fn spawn_detached(cmd: &mut std::process::Command) -> std::io::Result<std::process::Child> {
    use std::os::unix::process::CommandExt;
    unsafe {
        cmd.pre_exec(|| {
            libc::setsid();
            libc::setpriority(libc::PRIO_PROCESS, 0, 10);
            low_io_priority();
            Ok(())
        });
    }
    cmd.spawn()
}

/// No console window (the agent has none to share, so a console program would get a visible one;
/// everything `ramp` starts inherits its hidden console), its own process group, and below-normal
/// priority, which its children inherit (Windows cannot lower another process's I/O priority).
/// Out of Task Scheduler's job when the job allows it, so ending or restarting the task never
/// stops a refresh mid-write; a job that forbids breaking away refuses the flag, and then the
/// refresh runs inside it.
#[cfg(windows)]
fn spawn_detached(cmd: &mut std::process::Command) -> std::io::Result<std::process::Child> {
    use crate::win::{BELOW_NORMAL_PRIORITY_CLASS, CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW};
    use std::os::windows::process::CommandExt;
    let base = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | BELOW_NORMAL_PRIORITY_CLASS;
    cmd.creation_flags(base | CREATE_BREAKAWAY_FROM_JOB);
    match cmd.spawn() {
        Err(e) if e.raw_os_error() == Some(5) => {
            cmd.creation_flags(base);
            cmd.spawn()
        }
        other => other,
    }
}

/// Whether a process ramp recorded has exited: kill(pid, 0) failing with ESRCH (signal 0 only
/// checks that it exists).
#[cfg(unix)]
fn process_gone(pid: i32) -> bool {
    (unsafe { libc::kill(pid, 0) }) != 0 && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
}

#[cfg(windows)]
fn process_gone(pid: i32) -> bool {
    crate::win::process_gone(pid as u32)
}

#[cfg(target_os = "macos")]
fn low_io_priority() {
    extern "C" {
        fn setiopolicy_np(iotype: libc::c_int, scope: libc::c_int, policy: libc::c_int) -> libc::c_int;
    }
    // IOPOL_TYPE_DISK, IOPOL_SCOPE_PROCESS, IOPOL_THROTTLE
    unsafe { setiopolicy_np(0, 0, 3) };
}

#[cfg(target_os = "linux")]
fn low_io_priority() {
    // ioprio_set(IOPRIO_WHO_PROCESS, 0, IOPRIO_CLASS_IDLE << 13)
    unsafe { libc::syscall(libc::SYS_ioprio_set, 1, 0, 3 << 13) };
}

#[cfg(all(unix, not(any(target_os = "macos", target_os = "linux"))))]
fn low_io_priority() {}

#[derive(Debug)]
enum Outcome {
    Ok(Value),
    Revoked,
    Unsupported,
    Unavailable,
}

/// The same classes as ramp's `_sync_check`.
fn classify(status: StatusCode, body: &[u8]) -> Outcome {
    match status.as_u16() {
        401 | 403 => Outcome::Revoked,
        404 | 405 | 501 => Outcome::Unsupported,
        200 => serde_json::from_slice(body).map(Outcome::Ok).unwrap_or(Outcome::Unavailable),
        _ => Outcome::Unavailable,
    }
}

/// ramp's `_fetch_defaults_version` digest: sha256 of `json.dumps(covered, sort_keys=True)`,
/// first 16 hex digits.
pub fn defaults_digest(body: &Value) -> Option<String> {
    // ramp reads only an object here; anything else is no usable answer
    let harnesses = body.get("harnesses").filter(|h| h.is_object())?;
    let covered = if body.get("switchyard_offered") == Some(&Value::Bool(true)) {
        serde_json::json!({"harnesses": harnesses, "switchyard_offered": true})
    } else {
        harnesses.clone()
    };
    let mut text = String::new();
    py_dumps(&covered, &mut text);
    let hex = format!("{:x}", Sha256::digest(text.as_bytes()));
    Some(hex[..16].to_string())
}

/// Python's `json.dumps(value, sort_keys=True)`: ", " and ": " separators, ASCII-only output.
fn py_dumps(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => match (n.as_i64(), n.as_u64(), n.as_f64()) {
            (Some(i), _, _) => out.push_str(&i.to_string()),
            (_, Some(u), _) => out.push_str(&u.to_string()),
            (_, _, Some(f)) => out.push_str(&py_float(f)),
            _ => out.push_str(&n.to_string()),
        },
        Value::String(s) => py_str(s, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                py_dumps(x, out);
            }
            out.push(']');
        }
        Value::Object(m) => {
            // UTF-8 byte order is code point order, which is how Python sorts str keys
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            out.push('{');
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                py_str(k, out);
                out.push_str(": ");
                py_dumps(&m[k.as_str()], out);
            }
            out.push('}');
        }
    }
}

fn py_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 || (c as u32) > 0x7e => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{u:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Python's `repr(float)`: shortest round trip, exponent outside [1e-4, 1e16).
fn py_float(f: f64) -> String {
    if f.is_nan() {
        return "NaN".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "Infinity".into() } else { "-Infinity".into() };
    }
    let a = f.abs();
    if a != 0.0 && !(1e-4..1e16).contains(&a) {
        // Rust's {:e} is shortest round trip too: "1.5e-5" -> Python "1.5e-05"
        let s = format!("{f:e}");
        let (m, e) = s.split_once('e').unwrap();
        let e: i32 = e.parse().unwrap();
        return format!("{m}e{}{:02}", if e < 0 { '-' } else { '+' }, e.abs());
    }
    let s = format!("{f}");
    if s.contains('.') { s } else { format!("{s}.0") }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unacknowledged_changes_retry_after_an_hour() {
        let mut changes = ChangeRetries::default();
        let t = 100.0;
        assert!(changes.should_refresh("sync".into(), "v2".into(), t));
        assert!(!changes.should_refresh("sync".into(), "v2".into(), t + 300.0));
        assert!(changes.should_refresh("sync".into(), "v2".into(), t + CHANGE_RETRY_SECONDS));
        // Suppressed checks must not slide the next retry forward forever.
        assert!(!changes.should_refresh("sync".into(), "v2".into(), t + 2.0 * CHANGE_RETRY_SECONDS - 1.0));
        assert!(changes.should_refresh("sync".into(), "v2".into(), t + 2.0 * CHANGE_RETRY_SECONDS));
    }

    #[test]
    fn a_close_triggered_pass_runs_again_only_if_its_processes_stay_listed() {
        let mut passes = WaitPasses::default();
        assert!(passes.should_run("cursor_wait_pids", vec![7], 100.0));
        assert!(!passes.should_run("cursor_wait_pids", vec![7], 100.0 + WAIT_RETRY_SECONDS - 1.0));
        // Still listed after the retry window: the sync never ran, so run it.
        assert!(passes.should_run("cursor_wait_pids", vec![7], 100.0 + WAIT_RETRY_SECONDS));
        assert!(passes.should_run("cowork_wait_pids", vec![7], 101.0));
    }

    #[test]
    fn changed_answers_and_connections_retry_independently() {
        let mut changes = ChangeRetries::default();
        assert!(changes.should_refresh("key-a/sync".into(), "v2".into(), 100.0));
        assert!(changes.should_refresh("key-b/sync".into(), "v2".into(), 100.0));
        assert!(changes.should_refresh("key-a/defaults".into(), "d2".into(), 100.0));
        assert!(!changes.should_refresh("key-a/sync".into(), "v2".into(), 101.0));
        assert!(changes.should_refresh("key-a/sync".into(), "v3".into(), 101.0));
        changes.acknowledge("key-a/sync");
        assert!(changes.should_refresh("key-a/sync".into(), "v3".into(), 102.0));
        assert!(!changes.should_refresh("key-b/sync".into(), "v2".into(), 102.0));
    }

    #[test]
    fn python_dumps() {
        let v = serde_json::json!({"b": [1, 2.5, true, null], "a": {"é": "x\"y\n", "z": 1e-5, "y": 1e16, "w": 3.0}, "c": "😀"});
        let mut s = String::new();
        py_dumps(&v, &mut s);
        // python3 -c 'import json; print(json.dumps({...}, sort_keys=True))'
        assert_eq!(s, r#"{"a": {"w": 3.0, "y": 1e+16, "z": 1e-05, "\u00e9": "x\"y\n"}, "b": [1, 2.5, true, null], "c": "\ud83d\ude00"}"#);
    }

    #[test]
    fn take_restart_marker_consumes_once() {
        let dir = std::env::temp_dir().join(format!("rrh-restart-marker-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let scheduler = Scheduler::new(Config {
            ramp: dir.join("ramp"),
            env_file: dir.join("env.json"),
            manifest: dir.join("manifest.json"),
            opt_out: dir.join("router-sync-opted-out"),
            interval: Duration::from_secs(60),
            log: None,
        });
        assert!(!scheduler.take_restart_marker());
        let marker = dir.join("router-agent-restart");
        std::fs::write(&marker, "1\n").unwrap();
        assert!(scheduler.take_restart_marker());
        assert!(!marker.exists());
        assert!(!scheduler.take_restart_marker());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
