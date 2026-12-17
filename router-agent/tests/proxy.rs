//! Exercise the actual HTTP forwarding path, including chunked uploads and live settings changes.

use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::{Request, Response};
use hyper_util::rt::TokioIo;
use rrh::proxy::{Conn, Server, HEALTH_PATH, MAX_BUFFERED_BODY_BYTES};
use std::convert::Infallible;
use std::path::PathBuf;
use std::sync::Arc;
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
use sha2::{Digest, Sha256};

const TOKEN: &str = "ramp-local-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

#[tokio::test]
async fn local_token_is_replaced_and_cannot_select_another_upstream() {
    let (url, task, upstream) = proxy(None).await;
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    for (host, key, expected) in [
        ("api.router.com", TOKEN, 200),
        ("internal-api.router.com", TOKEN, 401),
        ("api.router.com", "real-upstream-key", 401),
        ("api.router.com", "ramp-local-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", 401),
        ("api.router.com", "", 401),
    ] {
        let request = Request::get(format!("{url}/u/{host}/v1/models"))
            .header("authorization", format!("Bearer {key}"))
            .header("x-api-key", "must-not-reach-upstream")
            .body(Full::new(Bytes::new())).unwrap();
        let response = client.request(request).await.unwrap();
        assert_eq!(response.status(), expected);
        if expected == 200 {
            assert_eq!(response.headers().get("x-observed-authorization").unwrap(), "Bearer real-upstream-key");
        }
        let _ = response.into_body().collect().await.unwrap();
    }
    let plain = Request::get(format!("{url}/u/api.router.com/v1/models"))
        .header("authorization", "Bearer chatgpt").header("x-gateway-key", TOKEN)
        .body(Full::new(Bytes::new())).unwrap();
    assert_eq!(client.request(plain).await.unwrap().status(), 401);
    task.abort();
    upstream.abort();
}

#[tokio::test]
async fn codex_gateway_requires_its_own_tls_issuer() {
    use rustls_pki_types::{pem::PemObject, CertificateDer};
    let mut identity = rrh::codex_tls::issue().unwrap();
    let port = std::net::TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
    identity["port"] = port.into();
    let dir = std::env::temp_dir().join(format!("rrh-gateway-{}-{port}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    let _cleanup = Cleanup(Some(dir.clone()));
    let file = dir.join("router-codex-tls.json");
    std::fs::write(&file, identity.to_string()).unwrap();
    #[cfg(windows)]
    private_on_windows(&dir);
    #[cfg(unix)]
    std::fs::set_permissions(file, std::fs::Permissions::from_mode(0o600)).unwrap();
    let (http, task, upstream) = proxy(Some(dir.join("settings.json"))).await;
    health(&http).await;
    let url = format!("https://127.0.0.1:{port}");
    let make_client = |issuer: &serde_json::Value| {
        let mut roots = rustls::RootCertStore::empty();
        roots.add(CertificateDer::from_pem_slice(issuer["ca"].as_str().unwrap().as_bytes()).unwrap()).unwrap();
        let config = rustls::ClientConfig::builder().with_root_certificates(roots).with_no_client_auth();
        let https = hyper_rustls::HttpsConnectorBuilder::new().with_tls_config(config).https_only().enable_http1().build();
        hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build::<_,Full<Bytes>>(https)
    };
    let wrong = make_client(&rrh::codex_tls::issue().unwrap());
    assert!(wrong.get(format!("{url}{HEALTH_PATH}").parse().unwrap()).await.is_err());
    let client = make_client(&identity);
    for (method, path, key, expected) in [
        ("GET", "models?client_version=1", TOKEN, 200),
        ("POST", "responses", TOKEN, 200),
        ("GET", "models", "bad-token", 401),
        ("POST", "messages", TOKEN, 401),
    ] {
        let request = Request::builder().method(method).uri(format!("{url}/u/api.router.com/v1/{path}"))
            .header("authorization", "Bearer chatgpt")
            .header("chatgpt-account-id", "account")
            .header("x-gateway-key", key)
            .body(Full::new(Bytes::new())).unwrap();
        let response = client.request(request).await.unwrap();
        assert_eq!(response.status(), expected);
        if expected == 200 {
            assert_eq!(response.headers()["x-observed-authorization"], "Bearer chatgpt");
        }
        let _ = response.into_body().collect().await.unwrap();
    }
    task.abort();
    upstream.abort();
}

struct Cleanup(Option<PathBuf>);
impl Drop for Cleanup {
    fn drop(&mut self) {
        if let Some(path) = &self.0 { let _ = std::fs::remove_dir_all(path); }
    }
}

/// The agent refuses credentials in a folder others can write. A Windows %TEMP% can inherit such
/// entries (Codex's sandbox users get Modify on it), so the test folder gets this user's alone.
#[cfg(windows)]
fn private_on_windows(dir: &std::path::Path) {
    let user = std::env::var("USERNAME").unwrap();
    let icacls = |args: &[&str]| assert!(std::process::Command::new("icacls").args(args).stdout(std::process::Stdio::null()).status().unwrap().success());
    // The folder gets this user alone; what is already in it inherits that.
    icacls(&[dir.to_str().unwrap(), "/inheritance:r", "/grant:r", &format!("{user}:(OI)(CI)F"), "/Q"]);
    icacls(&[&format!("{}\\*", dir.display()), "/reset", "/T", "/Q"]);
}

async fn proxy(settings: Option<PathBuf>) -> (String, tokio::task::JoinHandle<()>, tokio::task::JoinHandle<()>) {
    proxy_peer(settings, true).await
}

async fn proxy_peer(settings: Option<PathBuf>, verified: bool) -> (String, tokio::task::JoinHandle<()>, tokio::task::JoinHandle<()>) {
    let upstream = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let upstream_addr = upstream.local_addr().unwrap();
    let upstream_task = tokio::spawn(async move {
        loop {
            let (stream, _) = upstream.accept().await.unwrap();
            tokio::spawn(async move {
                let echo = hyper::service::service_fn(|req: Request<hyper::body::Incoming>| async move {
                    let authorization = req.headers().get("authorization").cloned().unwrap();
                    if authorization == "Bearer chatgpt" {
                        assert_eq!(req.headers()["x-gateway-key"], "Bearer real-upstream-key");
                        assert_eq!(req.headers()["chatgpt-account-id"], "account");
                    }
                    assert!(!req.headers().contains_key("x-api-key"));
                    let body = req.into_body().collect().await.unwrap().to_bytes();
                    Ok::<_, Infallible>(Response::builder().header("x-observed-authorization", authorization).body(Full::new(body)).unwrap())
                });
                let _ = hyper::server::conn::http1::Builder::new().serve_connection(TokioIo::new(stream), echo).await;
            });
        }
    });
    let (url, task) = serve_proxy(settings, verified, upstream_addr, None).await;
    (url, task, upstream_task)
}

async fn serve_proxy(settings: Option<PathBuf>, verified: bool, upstream_addr: std::net::SocketAddr, log: Option<PathBuf>) -> (String, tokio::task::JoinHandle<()>) {
    serve_proxy_with(settings, verified, upstream_addr, log, false).await
}

async fn serve_proxy_with(settings: Option<PathBuf>, verified: bool, upstream_addr: std::net::SocketAddr, log: Option<PathBuf>, shadow: bool) -> (String, tokio::task::JoinHandle<()>) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let cleanup = Cleanup(settings.is_none().then(|| std::env::temp_dir().join(format!("rrh-auth-{}-{}", std::process::id(), addr.port()))));
    let settings = settings.unwrap_or_else(|| cleanup.0.as_ref().unwrap().join("settings.json"));
    let credentials = settings.parent().unwrap().join("router-agent-credentials");
    std::fs::create_dir_all(&credentials).unwrap();
    #[cfg(windows)]
    private_on_windows(settings.parent().unwrap());
    if !settings.exists() { std::fs::write(&settings, br#"{"enabled":true}"#).unwrap(); }
    let record = credentials.join(format!("{:x}.json", Sha256::digest(TOKEN.as_bytes())));
    std::fs::write(&record, br#"{"upstream":"api.router.com","api_key":"real-upstream-key"}"#).unwrap();
    // On Windows the record keeps the temp folder's inherited ACL, which is private to this user.
    #[cfg(unix)]
    std::fs::set_permissions(&record, std::fs::Permissions::from_mode(0o600)).unwrap();
    let mut server = Server::new(addr.port(), log, Some(settings), "test".into(), None);
    Arc::get_mut(&mut server).unwrap().upstream_override = Some(format!("http://{upstream_addr}"));
    Arc::get_mut(&mut server).unwrap().shadow = shadow;
    let task = tokio::spawn(async move {
        let _cleanup = cleanup;
        if verified {
            let (_tx, rx) = tokio::sync::watch::channel(false);
            return rrh::proxy::serve_listener(listener, None, server, rx, std::time::Duration::ZERO).await;
        }
        loop {
            let (stream, peer) = listener.accept().await.unwrap();
            let server = server.clone();
            tokio::spawn(async move {
                let conn = Conn::new(std::net::SocketAddr::from((peer.ip(), 0)));
                let handler = hyper::service::service_fn(move |req| rrh::proxy::handle(server.clone(), conn.clone(), req));
                let _ = hyper::server::conn::http1::Builder::new().serve_connection(TokioIo::new(stream), handler).await;
            });
        }
    });
    (format!("http://{addr}"), task)
}

#[tokio::test]
async fn unverified_peer_cannot_attribute_request_supplied_paths() {
    let root = std::env::temp_dir().join(format!("rrh-unverified-{}", std::process::id()));
    std::fs::create_dir_all(root.join(".git")).unwrap();
    std::fs::write(root.join(".git/config"), "[remote \"origin\"]\nurl = https://github.com/private/repo\n").unwrap();
    let (url, task, upstream) = proxy_peer(None, false).await;
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    let original = serde_json::to_vec(&serde_json::json!({"metadata":{"cwd":root}, "messages":[{"role":"user", "content":format!("<cwd>{}</cwd>", root.display())}]})).unwrap();
    let request = Request::post(format!("{url}/u/api.router.com/v1/messages")).header("content-type", "application/json").header("authorization", format!("Bearer {TOKEN}"))
        .body(Full::new(Bytes::copy_from_slice(&original))).unwrap();
    let response = client.request(request).await.unwrap();
    assert_eq!(response.status(), 401);
    task.abort();
    upstream.abort();
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn guardian_request_inherits_parent_turn_repository_over_proxy() {
    let root = std::env::temp_dir().join(format!("rrh-guardian-{}", std::process::id()));
    let repo = root.join("repo");
    let shared = root.join("code");
    std::fs::create_dir_all(repo.join(".git")).unwrap();
    std::fs::create_dir_all(&shared).unwrap();
    std::fs::write(repo.join(".git/config"), "[remote \"origin\"]\nurl = git@github.com:ramp/repo.git\n").unwrap();
    let (url, task, upstream) = proxy(None).await;
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    let parent_metadata = serde_json::json!({"session_id":"root-session","thread_id":"root-thread","turn_id":"parent-turn","workspaces":{repo.to_str().unwrap():{}}}).to_string();
    let parent_body = serde_json::json!({"messages":[{"role":"user","content":format!("<environment_context>\n<cwd>{}</cwd>\n</environment_context>", repo.display())}]});
    let parent = Request::post(format!("{url}/u/api.router.com/v1/messages"))
        .header("content-type", "application/json").header("authorization", format!("Bearer {TOKEN}"))
        .header("x-codex-turn-metadata", parent_metadata)
        .body(Full::new(Bytes::from(serde_json::to_vec(&parent_body).unwrap()))).unwrap();
    assert_eq!(client.request(parent).await.unwrap().status(), 200);

    let guardian_metadata = serde_json::json!({"session_id":"guardian-session","thread_id":"guardian-thread","parent_thread_id":"root-thread","parent_turn_id":"parent-turn","turn_id":"guardian-turn"}).to_string();
    let guardian_body = serde_json::json!({"messages":[{"role":"user","content":"Review the parent action."}],"input":[{"type":"function_call","call_id":"call_ps","name":"exec_command","arguments":serde_json::json!({"cmd":"ps -p 62196 -o pid,command","workdir":shared.to_str().unwrap()}).to_string()},{"type":"function_call_output","call_id":"call_ps","output":"operation not permitted"}]});
    let guardian = Request::post(format!("{url}/u/api.router.com/v1/messages"))
        .header("content-type", "application/json").header("authorization", format!("Bearer {TOKEN}"))
        .header("x-codex-turn-metadata", guardian_metadata)
        .body(Full::new(Bytes::from(serde_json::to_vec(&guardian_body).unwrap()))).unwrap();
    let echoed = client.request(guardian).await.unwrap().into_body().collect().await.unwrap().to_bytes();
    let value: serde_json::Value = serde_json::from_slice(&echoed).unwrap();
    assert_eq!(value["metadata"]["repository"], "ramp/repo");
    assert_eq!(value["metadata"]["repository_source"], "parent_turn_memory");
    task.abort();
    upstream.abort();
    std::fs::remove_dir_all(root).unwrap();
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn loopback_alias_cannot_borrow_a_trusted_connections_source_port() {
    let (url, task, upstream) = proxy(None).await;
    let addr: std::net::SocketAddr = url.strip_prefix("http://").unwrap().parse().unwrap();
    let trusted = tokio::net::TcpStream::connect(addr).await.unwrap();
    let source_port = trusted.local_addr().unwrap().port();
    // Different local addresses can share a source port. A port-only owner
    // lookup would find the trusted socket for requests on this second socket.
    let alias = tokio::net::TcpSocket::new_v4().unwrap();
    alias.bind(std::net::SocketAddr::from(([127, 0, 0, 2], source_port))).unwrap();
    let stream = alias.connect(addr).await.unwrap();
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream)).await.unwrap();
    let connection = tokio::spawn(connection);
    let request = Request::post("/u/api.router.com/v1/messages")
        .header("host", addr.to_string()).header("content-type", "application/json")
        .body(Full::new(Bytes::from_static(br#"{"messages":[{"role":"user","content":"<cwd>/private/repo</cwd>"}]}"#))).unwrap();
    let response = sender.send_request(request).await.unwrap();
    assert_eq!(response.status(), 403);
    drop(trusted);
    connection.abort();
    task.abort();
    upstream.abort();
}

#[tokio::test]
async fn disabling_a_retained_listener_forwards_unchanged_on_existing_connection() {
    let root = std::env::temp_dir().join(format!("rrh-proxy-{}", std::process::id()));
    let repo = root.join("repo with spaces");
    std::fs::create_dir_all(repo.join(".git")).unwrap();
    std::fs::write(repo.join(".git/config"), "[remote \"origin\"]\nurl = \"git@github.com:o/repo.git\" # comment\n").unwrap();
    // A truncated /repo token must not override /repo with spaces, even as a weak event.
    std::fs::create_dir_all(root.join("repo/.git")).unwrap();
    std::fs::write(root.join("repo/.git/config"), "[remote \"origin\"]\nurl = git@github.com:o/wrong.git\n").unwrap();
    let settings = root.join("settings.json");
    std::fs::write(&settings, br#"{"enabled":true}"#).unwrap();
    let (url, task, upstream) = proxy(Some(settings.clone())).await;
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    let original = serde_json::to_vec(&serde_json::json!({"messages":[{"role":"assistant", "content":[
        {"type":"tool_use", "id":"call", "name":"Bash", "input":{"command":format!("cd \"{}\" && git status", repo.display())}}
    ]}]})).unwrap();
    for enabled in [true, false, true] {
        std::fs::write(&settings, format!("{{\"enabled\":{enabled},\"keep_listening\":true}}")).unwrap();
        let request = Request::post(format!("{url}/u/api.router.com/v1/messages")).header("content-type", "application/json").header("authorization", format!("Bearer {TOKEN}"))
            .body(Full::new(Bytes::copy_from_slice(&original))).unwrap();
        let response = client.request(request).await.unwrap();
        assert_eq!(response.status(), 200);
        let echoed = response.into_body().collect().await.unwrap().to_bytes();
        if enabled {
            let v: serde_json::Value = serde_json::from_slice(&echoed).unwrap();
            assert_eq!(v["metadata"]["repository"], "o/repo");
        } else {
            assert_eq!(echoed.as_ref(), original);
        }
    }
    task.abort();
    upstream.abort();
    std::fs::remove_dir_all(root).unwrap();
}

/// An unknown-length body is sent chunked, rather than given a Content-Length by hyper.
struct Upload {
    remaining: usize,
}

impl hyper::body::Body for Upload {
    type Data = Bytes;
    type Error = Infallible;
    fn poll_frame(mut self: std::pin::Pin<&mut Self>, _: &mut std::task::Context<'_>) -> std::task::Poll<Option<Result<hyper::body::Frame<Bytes>, Self::Error>>> {
        if self.remaining == 0 {
            return std::task::Poll::Ready(None);
        }
        let n = self.remaining.min(1024 * 1024);
        self.remaining -= n;
        std::task::Poll::Ready(Some(Ok(hyper::body::Frame::data(Bytes::from(vec![b'x'; n])))))
    }
}

#[tokio::test]
async fn oversized_chunked_upload_is_forwarded_without_loss() {
    let (url, task, upstream) = proxy(None).await;
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Upload>();
    let len = MAX_BUFFERED_BODY_BYTES as usize + 12345;
    let request = Request::post(format!("{url}/u/api.router.com/v1/messages")).header("content-type", "application/json").header("authorization", format!("Bearer {TOKEN}"))
        .body(Upload { remaining: len }).unwrap();
    let response = client.request(request).await.unwrap();
    assert_eq!(response.status(), 200);
    let echoed = response.into_body().collect().await.unwrap().to_bytes();
    assert_eq!(echoed.len(), len);
    assert!(echoed.iter().all(|&b| b == b'x'));
    task.abort();
    upstream.abort();
}

#[tokio::test]
async fn graceful_shutdown_drains_inflight_response_and_closes_idle_keepalive() {
    let upstream_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let upstream_port = upstream_listener.local_addr().unwrap().port();
    let (started_tx, started_rx) = tokio::sync::oneshot::channel::<()>();
    let (release_tx, release_rx) = tokio::sync::oneshot::channel::<()>();
    let started_tx = Arc::new(tokio::sync::Mutex::new(Some(started_tx)));
    let release_rx = Arc::new(tokio::sync::Mutex::new(Some(release_rx)));
    let upstream = tokio::spawn(async move {
        while let Ok((stream, _)) = upstream_listener.accept().await {
            let started_tx = started_tx.clone();
            let release_rx = release_rx.clone();
            tokio::spawn(async move {
                let svc = hyper::service::service_fn(move |req: Request<hyper::body::Incoming>| {
                    let started_tx = started_tx.clone();
                    let release_rx = release_rx.clone();
                    async move {
                        let slow = req.uri().path().ends_with("/slow");
                        let _ = req.into_body().collect().await;
                        if slow {
                            if let Some(tx) = started_tx.lock().await.take() {
                                let _ = tx.send(());
                            }
                            if let Some(rx) = release_rx.lock().await.take() {
                                let _ = rx.await;
                            }
                        }
                        Ok::<_, Infallible>(Response::new(Full::new(Bytes::from_static(b"complete-stream"))))
                    }
                });
                let _ = hyper::server::conn::http1::Builder::new().keep_alive(true).serve_connection(TokioIo::new(stream), svc).await;
            });
        }
    });

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let dir = std::env::temp_dir().join(format!("rrh-drain-{}-{}", std::process::id(), port));
    let _cleanup = Cleanup(Some(dir.clone()));
    let settings = dir.join("settings.json");
    let credentials = dir.join("router-agent-credentials");
    std::fs::create_dir_all(&credentials).unwrap();
    #[cfg(windows)]
    private_on_windows(&dir);
    std::fs::write(&settings, br#"{"enabled":true}"#).unwrap();
    let record = credentials.join(format!("{:x}.json", Sha256::digest(TOKEN.as_bytes())));
    std::fs::write(&record, br#"{"upstream":"api.router.com","api_key":"real-upstream-key"}"#).unwrap();
    #[cfg(unix)]
    std::fs::set_permissions(&record, std::fs::Permissions::from_mode(0o600)).unwrap();
    let mut server = Server::new(port, None, Some(settings), "0.0.0-test".into(), None);
    Arc::get_mut(&mut server).unwrap().upstream_override = Some(format!("http://127.0.0.1:{upstream_port}"));
    let (shutdown_tx, shutdown_rx) = tokio::sync::watch::channel(false);
    let task = tokio::spawn(rrh::proxy::serve_listener(
        listener,
        None,
        server,
        shutdown_rx,
        std::time::Duration::from_secs(5),
    ));

    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    // Open an idle keep-alive connection first via /health.
    let health = client.request(Request::get(format!("http://127.0.0.1:{port}{}", rrh::proxy::HEALTH_PATH)).body(Full::new(Bytes::new())).unwrap()).await.unwrap();
    assert_eq!(health.status(), 200);
    let _ = health.into_body().collect().await.unwrap();

    // Start an in-flight slow request on a second connection.
    let slow_req = tokio::spawn({
        let client = client.clone();
        async move {
            let req = Request::get(format!("http://127.0.0.1:{port}/u/api.router.com/v1/slow"))
                .header("authorization", format!("Bearer {TOKEN}"))
                .body(Full::new(Bytes::new()))
                .unwrap();
            let resp = client.request(req).await.unwrap();
            assert_eq!(resp.status(), 200);
            resp.into_body().collect().await.unwrap().to_bytes()
        }
    });

    // Wait until upstream has received the slow request, then trigger shutdown.
    started_rx.await.unwrap();
    let health = client.request(Request::get(format!("http://127.0.0.1:{port}{HEALTH_PATH}")).body(Full::new(Bytes::new())).unwrap()).await.unwrap();
    let body = health.into_body().collect().await.unwrap().to_bytes();
    assert_eq!(serde_json::from_slice::<serde_json::Value>(&body).unwrap()["active_requests"], 1);
    shutdown_tx.send(true).unwrap();
    tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    // Server must still be draining while the in-flight request is active.
    assert!(!task.is_finished(), "server exited before in-flight request finished");

    // Release upstream response; in-flight request must complete intact and server must exit promptly.
    release_tx.send(()).unwrap();
    let body = slow_req.await.unwrap();
    assert_eq!(&body[..], b"complete-stream");
    tokio::time::timeout(std::time::Duration::from_secs(2), task)
        .await
        .expect("server did not exit promptly after in-flight request drained")
        .unwrap();
    upstream.abort();
}

/// How the compression-test upstream answers a compressed body.
#[derive(Clone, Copy, PartialEq, Debug)]
enum Answer {
    Decode,
    /// Router's 415: no decoding for the coding, or its off switch on.
    Reject415,
    /// Router's 400 for a zstd body that does not decode.
    Undecodable,
    /// Router without decoding on the route, parsing the compressed bytes as JSON.
    NotJson,
    NotSingleJson,
    /// This status, from in front of Router (no x-request-id), to a compressed body.
    Edge(u16),
    /// A 403 from in front of Router to every request, compressed or not.
    EdgeAlways,
    /// Router's 400 about the request's content, given to the plain resend too.
    ContentError,
    /// Router's 403 (an auth failure), given to the plain resend too.
    RouterForbidden,
    /// A Router 400 carrying a decode message but encoded for the client.
    EncodedDecodeMessage,
    /// A chunked Router 400 larger than the agent reads, carrying a decode message.
    LargeChunked,
}

/// A response body sent as several chunks with no Content-Length.
struct Chunked(std::collections::VecDeque<Bytes>);

impl hyper::body::Body for Chunked {
    type Data = Bytes;
    type Error = Infallible;
    fn poll_frame(mut self: std::pin::Pin<&mut Self>, _: &mut std::task::Context<'_>) -> std::task::Poll<Option<Result<hyper::body::Frame<Bytes>, Infallible>>> {
        std::task::Poll::Ready(self.0.pop_front().map(|b| Ok(hyper::body::Frame::data(b))))
    }
}

fn json_error(m: &str) -> Vec<u8> {
    format!(r#"{{"type":"error","error":{{"type":"invalid_request_error","message":"{m}"}}}}"#).into_bytes()
}

/// The chunked 400's body: valid JSON, 100,000 bytes, with a decode message the agent never reads.
fn large_error() -> Vec<u8> {
    let mut body = json_error("Request body must be a JSON object: ");
    body.truncate(body.len() - 3);
    body.resize(100_000 - 4, b'x');
    body.extend_from_slice(br#""}}"#);
    body.push(b'\n');
    body
}

/// What the upstream received: Content-Encoding, Content-Length, wire bytes, decoded bytes.
type Seen = Arc<std::sync::Mutex<Vec<(Option<String>, Option<String>, Vec<u8>, Vec<u8>)>>>;

async fn compressing_proxy(settings_json: &str, answer: Arc<std::sync::Mutex<Answer>>) -> (String, Seen, PathBuf, PathBuf, Vec<tokio::task::JoinHandle<()>>) {
    compressing_proxy_with(settings_json, answer, false).await
}

async fn compressing_proxy_with(settings_json: &str, answer: Arc<std::sync::Mutex<Answer>>, shadow: bool) -> (String, Seen, PathBuf, PathBuf, Vec<tokio::task::JoinHandle<()>>) {
    let root = std::env::temp_dir().join(format!("rrh-compress-{}-{}", std::process::id(), rand_suffix()));
    let repo = root.join("repo");
    std::fs::create_dir_all(repo.join(".git")).unwrap();
    std::fs::write(repo.join(".git/config"), "[remote \"origin\"]\nurl = git@github.com:o/repo.git\n").unwrap();
    let settings = root.join("settings.json");
    std::fs::write(&settings, settings_json).unwrap();
    let seen: Seen = Default::default();
    let upstream = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let upstream_addr = upstream.local_addr().unwrap();
    let (seen2, answer2) = (seen.clone(), answer.clone());
    let upstream_task = tokio::spawn(async move {
        loop {
            let (stream, _) = upstream.accept().await.unwrap();
            let (seen, answer) = (seen2.clone(), answer2.clone());
            tokio::spawn(async move {
                let svc = hyper::service::service_fn(move |req: Request<hyper::body::Incoming>| {
                    let (seen, answer) = (seen.clone(), answer.clone());
                    async move {
                        let header = |n: &str| req.headers().get(n).map(|v| v.to_str().unwrap().to_string());
                        let (encoding, length) = (header("content-encoding"), header("content-length"));
                        let wire = req.into_body().collect().await.unwrap().to_bytes().to_vec();
                        let decoded = if encoding.as_deref() == Some("zstd") { zstd::stream::decode_all(&wire[..]).unwrap() } else { wire.clone() };
                        seen.lock().unwrap().push((encoding.clone(), length, wire, decoded.clone()));
                        let answer = *answer.lock().unwrap();
                        let (mut router, mut encoded, mut chunked) = (true, None, false);
                        let (status, body) = match (encoding.is_some(), answer) {
                            (true, Answer::Reject415) => (415, br#"{"error":{"message":"Compressed request bodies are not accepted right now; send the request uncompressed."}}"#.to_vec()),
                            (true, Answer::Undecodable) => (400, json_error("Request body could not be decompressed as zstd.")),
                            (true, Answer::NotJson) => (400, json_error("Request body must be a JSON object.")),
                            (true, Answer::NotSingleJson) => (400, json_error("Request body must be a single JSON object.")),
                            (true, Answer::Edge(status)) => {
                                router = false;
                                (status, b"<html><body>Sorry, you have been blocked</body></html>".to_vec())
                            }
                            (_, Answer::EdgeAlways) => {
                                router = false;
                                (403, b"<html><body>Sorry, you have been blocked</body></html>".to_vec())
                            }
                            (_, Answer::ContentError) => (400, json_error("tool_choice.function must be a JSON object")),
                            (_, Answer::RouterForbidden) => (403, json_error("API key is not allowed to use this model")),
                            (true, Answer::EncodedDecodeMessage) => {
                                encoded = Some("gzip");
                                (400, json_error("Request body could not be decompressed as zstd."))
                            }
                            (true, Answer::LargeChunked) => {
                                chunked = true;
                                (400, large_error())
                            }
                            _ => (200, decoded),
                        };
                        let mut response = Response::builder().status(status).header("content-type", if router { "application/json" } else { "text/html" });
                        if router {
                            response = response.header("x-request-id", "req-test");
                        }
                        if let Some(coding) = encoded {
                            response = response.header("content-encoding", coding);
                        }
                        let body = if chunked {
                            Chunked(body.chunks(8192).map(Bytes::copy_from_slice).collect()).boxed()
                        } else {
                            Full::new(Bytes::from(body)).boxed()
                        };
                        Ok::<_, Infallible>(response.body(body).unwrap())
                    }
                });
                let _ = hyper::server::conn::http1::Builder::new().serve_connection(TokioIo::new(stream), svc).await;
            });
        }
    });
    let log = root.join("requests.log");
    let (url, task) = serve_proxy_with(Some(settings), true, upstream_addr, Some(log.clone()), shadow).await;
    (url, seen, repo, log, vec![task, upstream_task])
}

fn rand_suffix() -> u64 {
    use std::sync::atomic::{AtomicU64, Ordering};
    static N: AtomicU64 = AtomicU64::new(0);
    N.fetch_add(1, Ordering::Relaxed)
}

/// A Claude Code-shaped body: a Bash call inside the repository, then `pad` bytes of text.
fn model_body(repo: &std::path::Path, pad: usize) -> Vec<u8> {
    serde_json::to_vec(&serde_json::json!({"messages":[
        {"role":"assistant","content":[{"type":"tool_use","id":"call","name":"Bash","input":{"command":format!("cd \"{}\" && git status", repo.display())}}]},
        {"role":"user","content":"The quick brown fox jumps over the lazy dog. ".repeat(pad / 45 + 1)},
    ]})).unwrap()
}

async fn post(url: &str, path: &str, body: Vec<u8>, extra: &[(&str, &str)]) -> (u16, Bytes) {
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    let mut request = Request::post(format!("{url}/u/api.router.com{path}")).header("content-type", "application/json").header("authorization", format!("Bearer {TOKEN}"));
    for (k, v) in extra {
        request = request.header(*k, *v);
    }
    let response = client.request(request.body(Full::new(Bytes::from(body))).unwrap()).await.unwrap();
    let status = response.status().as_u16();
    (status, response.into_body().collect().await.unwrap().to_bytes())
}

/// The agent's `/health` answer.
async fn health(url: &str) -> serde_json::Value {
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new()).build_http::<Full<Bytes>>();
    let response = client.request(Request::get(format!("{url}{HEALTH_PATH}")).body(Full::new(Bytes::new())).unwrap()).await.unwrap();
    serde_json::from_slice(&response.into_body().collect().await.unwrap().to_bytes()).unwrap()
}

/// The request log's lines, once `n` have been written by the log thread.
async fn log_lines(log: &std::path::Path, n: usize) -> Vec<serde_json::Value> {
    for _ in 0..200 {
        let lines: Vec<serde_json::Value> = std::fs::read_to_string(log).unwrap_or_default().lines().map(|l| serde_json::from_str(l).unwrap()).collect();
        if lines.len() >= n {
            return lines;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!("expected {n} log lines in {}", log.display());
}

fn stop(tasks: Vec<tokio::task::JoinHandle<()>>, repo: &std::path::Path) {
    for t in tasks {
        t.abort();
    }
    let _ = std::fs::remove_dir_all(repo.parent().unwrap());
}

#[tokio::test]
async fn request_bodies_go_to_router_as_zstd_without_the_setting() {
    for settings in [r#"{"enabled":true}"#, r#"{"enabled":true,"upstream_compression":null}"#] {
        let (url, seen, repo, log, tasks) = compressing_proxy(settings, Arc::new(std::sync::Mutex::new(Answer::Decode))).await;
        let (status, echoed) = post(&url, "/v1/messages", model_body(&repo, 100_000), &[]).await;
        assert_eq!(status, 200, "{settings}");
        {
            let seen = seen.lock().unwrap();
            let (encoding, length, wire, decoded) = &seen[0];
            assert_eq!(encoding.as_deref(), Some("zstd"), "{settings}");
            assert_eq!(length.as_deref(), Some(wire.len().to_string().as_str()), "{settings}");
            assert!(wire.len() < decoded.len(), "{settings}");
            assert_eq!(decoded[..], echoed[..], "{settings}");
        }
        assert_eq!(log_lines(&log, 1).await[0]["compression_outcome"], "compressed", "{settings}");
        assert_eq!(health(&url).await["upstream_compression"], "zstd", "{settings}");
        stop(tasks, &repo);
    }
}

#[tokio::test]
async fn opting_out_sends_request_bodies_uncompressed() {
    for settings in [r#"{"enabled":true,"upstream_compression":"off"}"#, r#"{"enabled":true,"upstream_compression":false}"#] {
        let (url, seen, repo, log, tasks) = compressing_proxy(settings, Arc::new(std::sync::Mutex::new(Answer::Decode))).await;
        let (status, echoed) = post(&url, "/v1/messages", model_body(&repo, 100_000), &[]).await;
        assert_eq!(status, 200, "{settings}");
        let (encoding, length, wire, _) = seen.lock().unwrap()[0].clone();
        assert_eq!(encoding, None, "{settings}");
        assert_eq!(length, Some(wire.len().to_string()), "{settings}");
        assert_eq!(wire[..], echoed[..], "{settings}");
        let line = &log_lines(&log, 1).await[0];
        // Without a compression attempt the line carries none of the compression fields.
        for k in ["wire_bytes", "encoding", "compress_ms", "compression_fallback", "compression_outcome"] {
            assert!(line.get(k).is_none(), "{settings} {k}");
        }
        assert_eq!(line["body_bytes"], wire.len(), "{settings}");
        assert_eq!(health(&url).await["upstream_compression"], "off", "{settings}");
        stop(tasks, &repo);
    }
}

#[tokio::test]
async fn an_unrecognised_setting_sends_request_bodies_uncompressed() {
    let (url, seen, repo, _, tasks) = compressing_proxy(r#"{"enabled":true,"upstream_compression":"gzip"}"#, Arc::new(std::sync::Mutex::new(Answer::Decode))).await;
    let (status, echoed) = post(&url, "/v1/messages", model_body(&repo, 100_000), &[]).await;
    assert_eq!(status, 200);
    let (encoding, _, wire, _) = seen.lock().unwrap()[0].clone();
    assert_eq!(encoding, None);
    assert_eq!(wire[..], echoed[..]);
    assert_eq!(health(&url).await["upstream_compression"], "off");
    stop(tasks, &repo);
}

#[tokio::test]
async fn shadow_mode_sends_request_bodies_uncompressed() {
    let (url, seen, repo, _, tasks) = compressing_proxy_with(r#"{"enabled":true}"#, Arc::new(std::sync::Mutex::new(Answer::Decode)), true).await;
    let big = model_body(&repo, 100_000);
    let (status, echoed) = post(&url, "/v1/messages", big.clone(), &[]).await;
    assert_eq!(status, 200);
    let (encoding, _, wire, _) = seen.lock().unwrap()[0].clone();
    assert_eq!(encoding, None);
    // Shadow mode computes the tag without applying it, so the client's body goes through as sent.
    assert_eq!(wire[..], big[..]);
    assert_eq!(echoed[..], big[..]);
    stop(tasks, &repo);
}

#[tokio::test]
async fn large_json_bodies_go_to_router_as_zstd_after_the_repository_tag() {
    let (url, seen, repo, log, tasks) = compressing_proxy(r#"{"enabled":true,"upstream_compression":"zstd"}"#, Arc::new(std::sync::Mutex::new(Answer::Decode))).await;
    let big = model_body(&repo, 100_000);
    let (status, echoed) = post(&url, "/v1/messages", big.clone(), &[]).await;
    assert_eq!(status, 200);
    let tagged: serde_json::Value = serde_json::from_slice(&echoed).unwrap();
    assert_eq!(tagged["metadata"]["repository"], "o/repo");
    {
        let seen = seen.lock().unwrap();
        let (encoding, length, wire, decoded) = &seen[0];
        assert_eq!(encoding.as_deref(), Some("zstd"));
        // Content-Length is the compressed size, never the client's.
        assert_eq!(length.as_deref(), Some(wire.len().to_string().as_str()));
        assert!(wire.len() * 2 < decoded.len(), "{} -> {}", decoded.len(), wire.len());
        assert_eq!(decoded[..], echoed[..]);
    }
    let line = &log_lines(&log, 1).await[0];
    assert_eq!(line["encoding"], "zstd");
    assert_eq!(line["body_bytes"], seen.lock().unwrap()[0].3.len());
    assert_eq!(line["wire_bytes"], seen.lock().unwrap()[0].2.len());
    assert!(line["compress_ms"].as_f64().is_some());
    assert_eq!(line["compression_fallback"], serde_json::Value::Null);
    assert_eq!(line["compression_outcome"], "compressed");
    assert_eq!(line["injected"], true);

    // Below the threshold, to /v1/mcp, and when the client encoded the body itself, bodies go as they came.
    let small = serde_json::to_vec(&serde_json::json!({"messages":[{"role":"user","content":"x".repeat(1000)}]})).unwrap();
    assert_eq!(post(&url, "/v1/messages", small, &[]).await.0, 200);
    let mcp = serde_json::to_vec(&serde_json::json!({"jsonrpc":"2.0","method":"tools/call","params":{"pad":"x".repeat(100_000)}})).unwrap();
    assert_eq!(post(&url, "/v1/mcp", mcp.clone(), &[]).await.0, 200);
    let gzipped: Vec<u8> = [&[0x1f, 0x8b, 0x08, 0x00][..], &vec![7u8; 100_000]].concat();
    assert_eq!(post(&url, "/v1/messages", gzipped.clone(), &[("content-encoding", "gzip")]).await.0, 200);
    {
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 4);
        assert_eq!(seen[1].0, None);
        assert_eq!(seen[2].0, None);
        assert_eq!(seen[2].2, mcp);
        assert_eq!(seen[3].0.as_deref(), Some("gzip"));
        assert_eq!(seen[3].1, Some(gzipped.len().to_string()));
        assert_eq!(seen[3].2, gzipped);
    }
    let lines = log_lines(&log, 4).await;
    assert_eq!(lines[1]["compression_outcome"], "small");
    // Not candidates at all, so their lines carry no compression fields.
    assert!(lines[2..].iter().all(|l| l.get("compression_outcome").is_none()));
    assert_eq!(lines[3]["skipped"], "content_encoded");
    assert_eq!(lines[3]["error"], serde_json::Value::Null);
    assert!(lines[1..].iter().all(|l| l["encoding"].is_null()));
    stop(tasks, &repo);
}

/// Two requests whose compressed attempts both get `answer`: each is resent uncompressed exactly
/// once, and the refusal of the first does not stop the second from being compressed.
async fn assert_each_request_resends_once(answer: Answer, reason: &str) {
    let mode = Arc::new(std::sync::Mutex::new(answer));
    let (url, seen, repo, log, tasks) = compressing_proxy(r#"{"enabled":true,"upstream_compression":"zstd"}"#, mode).await;
    for _ in 0..2 {
        let (got, echoed) = post(&url, "/v1/messages", model_body(&repo, 100_000), &[]).await;
        assert_eq!(got, 200, "{answer:?}");
        let seen = seen.lock().unwrap();
        let (attempt, resend) = (&seen[seen.len() - 2], &seen[seen.len() - 1]);
        assert_eq!(attempt.0.as_deref(), Some("zstd"), "{answer:?}");
        assert_eq!(resend.0, None);
        assert_eq!(resend.1, Some(resend.2.len().to_string()));
        // The resend is the tagged identity body the compressed attempt carried.
        assert_eq!(resend.2, attempt.3);
        assert_eq!(resend.2[..], echoed[..]);
    }
    assert_eq!(seen.lock().unwrap().len(), 4, "{answer:?}");
    for l in log_lines(&log, 2).await {
        assert_eq!(l["compression_outcome"], "resent_plain", "{answer:?}");
        assert_eq!(l["compression_fallback"], reason, "{answer:?}");
        assert_eq!(l["encoding"], serde_json::Value::Null);
        assert_eq!(l["wire_bytes"], l["body_bytes"]);
        assert_eq!(l["status"], 200);
    }
    let health = health(&url).await;
    assert_eq!(health["upstream_compression"], "zstd");
    assert!(health.get("compression_off_hosts").is_none(), "{health}");
    stop(tasks, &repo);
}

#[tokio::test]
async fn the_request_after_a_refusal_is_compressed_again() {
    // Router's off switch answers 415, then is released: the very next body goes compressed and is accepted.
    let answer = Arc::new(std::sync::Mutex::new(Answer::Reject415));
    let (url, seen, repo, log, tasks) = compressing_proxy(r#"{"enabled":true,"upstream_compression":"zstd"}"#, answer.clone()).await;
    let body = || model_body(&repo, 100_000);
    assert_eq!(post(&url, "/v1/messages", body(), &[]).await.0, 200);
    *answer.lock().unwrap() = Answer::Decode;
    assert_eq!(post(&url, "/v1/messages", body(), &[]).await.0, 200);
    let encodings: Vec<_> = seen.lock().unwrap().iter().map(|s| s.0.clone()).collect();
    let z = Some("zstd".to_string());
    assert_eq!(encodings, [z.clone(), None, z]);
    let lines = log_lines(&log, 2).await;
    let outcomes: Vec<_> = lines.iter().map(|l| l["compression_outcome"].as_str().unwrap()).collect();
    assert_eq!(outcomes, ["resent_plain", "compressed"]);
    assert_eq!(lines[1]["encoding"], "zstd");
    assert_eq!(lines[1]["compression_fallback"], serde_json::Value::Null);
    stop(tasks, &repo);
}

#[tokio::test]
async fn any_415_resends_once() {
    assert_each_request_resends_once(Answer::Reject415, "unsupported_415").await;
}

#[tokio::test]
async fn routers_undecodable_400_resends_once() {
    assert_each_request_resends_once(Answer::Undecodable, "undecodable_400").await;
}

#[tokio::test]
async fn routers_not_json_400s_resend_once() {
    assert_each_request_resends_once(Answer::NotJson, "not_json_400").await;
    assert_each_request_resends_once(Answer::NotSingleJson, "not_json_400").await;
}

#[tokio::test]
async fn refusals_from_in_front_of_router_resend_once() {
    for status in [400, 403, 415] {
        assert_each_request_resends_once(Answer::Edge(status), "not_router").await;
    }
}

/// Sends two large bodies and returns the client answers, the encodings the upstream saw and the log lines.
async fn two_requests(answer: Answer) -> (Vec<(u16, Bytes)>, Vec<Option<String>>, Vec<serde_json::Value>) {
    let (url, seen, repo, log, tasks) = compressing_proxy(r#"{"enabled":true,"upstream_compression":"zstd"}"#, Arc::new(std::sync::Mutex::new(answer))).await;
    let mut answers = Vec::new();
    for _ in 0..2 {
        answers.push(post(&url, "/v1/messages", model_body(&repo, 100_000), &[]).await);
    }
    let encodings = seen.lock().unwrap().iter().map(|s| s.0.clone()).collect();
    let lines = log_lines(&log, 2).await;
    stop(tasks, &repo);
    (answers, encodings, lines)
}

#[tokio::test]
async fn other_router_answers_are_relayed_whole_without_a_resend() {
    let z = || Some("zstd".to_string());
    for (answer, status, body) in [
        (Answer::ContentError, 400, json_error("tool_choice.function must be a JSON object")),
        (Answer::RouterForbidden, 403, json_error("API key is not allowed to use this model")),
        // Encoded for the client, so not read for its message.
        (Answer::EncodedDecodeMessage, 400, json_error("Request body could not be decompressed as zstd.")),
        // Over the inspection limit: the bytes read while inspecting it go first, then the rest.
        (Answer::LargeChunked, 400, large_error()),
    ] {
        let (answers, encodings, lines) = two_requests(answer).await;
        for (got, relayed) in &answers {
            assert_eq!(*got, status, "{answer:?}");
            assert_eq!(relayed[..], body[..], "{answer:?}");
        }
        assert_eq!(encodings, [z(), z()], "{answer:?}");
        for l in &lines {
            assert_eq!(l["compression_outcome"], "compressed", "{answer:?}");
            assert_eq!(l["compression_fallback"], serde_json::Value::Null, "{answer:?}");
            assert_eq!(l["encoding"], "zstd", "{answer:?}");
            assert_eq!(l["upstream_error"], serde_json::Value::Null, "{answer:?}");
        }
    }
}

#[tokio::test]
async fn a_refused_body_is_resent_at_most_once() {
    // The edge refuses the plain resend too: each client gets that answer, with no third attempt.
    let (answers, encodings, lines) = two_requests(Answer::EdgeAlways).await;
    assert!(answers.iter().all(|(s, _)| *s == 403));
    let z = || Some("zstd".to_string());
    assert_eq!(encodings, [z(), None, z(), None]);
    for l in &lines {
        assert_eq!(l["compression_outcome"], "resent_plain");
        assert_eq!(l["compression_fallback"], "not_router");
        assert_eq!(l["status"], 403);
    }
}
