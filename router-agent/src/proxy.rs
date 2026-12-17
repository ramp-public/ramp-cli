//! tokio + hyper 1.x proxy: `/u/<router host>/<path>` is forwarded to that Router host (allowlist
//! only), model requests get `metadata.repository`, and responses are relayed frame by frame.

use crate::attr::{self, Attribution, SessionMemory};
use crate::git::{RepoResolver, Resolved};
use crate::log::{self, Logger};
use crate::process;
use bytes::{Bytes, BytesMut};
use http_body_util::{combinators::BoxBody, BodyExt, Either, Full};
use hyper::body::{Body, Frame, Incoming};
use hyper::header::{HeaderMap, HeaderName, HeaderValue};
use hyper::{Method, Request, Response, StatusCode};
use hyper_util::client::legacy::{connect::HttpConnector, Client};
use serde_json::json;
use std::collections::HashSet;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::{Duration, Instant, SystemTime};

pub const SERVICE_NAME: &str = "ramp-router-agent";
pub const HEALTH_PATH: &str = "/__ramp_router_agent/health";
pub const UPSTREAM_PREFIX: &str = "/u/";
/// Requests up to this size are buffered and tagged; larger ones are streamed through untouched.
pub const MAX_BUFFERED_BODY_BYTES: u64 = 64 * 1024 * 1024;
pub const ROUTER_HOSTS: [&str; 5] = ["api.router.com", "internal-api.router.com", "qa-api.router.com", "qa-internal-api.router.com", "router-api.ramp.com"];
pub const ROUTER_HOST_SUFFIX: &str = ".router.com";
pub const MODEL_PATH_SUFFIXES: [&str; 5] = ["/responses", "/responses/compact", "/messages", "/chat/completions", "/completions"];
const HOP_BY_HOP: [&str; 10] = ["connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length"];
const UPSTREAM_READ_IDLE: Duration = Duration::from_secs(900);
const UPSTREAM_HEADER_TIMEOUT: Duration = Duration::from_secs(900);
/// Smaller bodies save too little upload time to be worth compressing.
const COMPRESS_MIN_BYTES: u64 = 32 * 1024;
/// Level 3 frames use at most a 2 MiB window. Router refuses zstd frames whose window exceeds
/// 8 MiB, so higher levels, `--long` and `--ultra` settings are not usable here.
const ZSTD_LEVEL: i32 = 3;
/// Inference routes whose bodies are large enough to be worth compressing. Router decodes one
/// Content-Encoding layer on every body route except `/v1/mcp`, but the rollout covers only these.
const COMPRESS_PATH_SUFFIXES: [&str; 6] = ["/v1/responses", "/v1/responses/compact", "/v1/chat/completions", "/v1/messages", "/v1/messages/count_tokens", "/v1/decisions"];
/// Router's 400 messages for a body that did not decode, and for one that is not a JSON object,
/// which is what a Router that does not decode a route makes of compressed bytes. Coding agents
/// send only JSON objects, so the second means the body was not decoded. Router's wording,
/// matched case-sensitively (ramp/router internal/httpserver/request_encoding.go, request_body.go).
const ROUTER_DECODE_400S: [(&str, ResendUncompressedReason); 3] = [
    ("Request body could not be decompressed", ResendUncompressedReason::Undecodable400),
    ("Request body must be a JSON object", ResendUncompressedReason::NotJson400),
    ("Request body must be a single JSON object", ResendUncompressedReason::NotJson400),
];
/// Router's error bodies are small; a 400 larger than this is relayed without being read.
const MAX_INSPECTED_ERROR_BYTES: u64 = 64 * 1024;
/// Router sets this on every response before any handler runs, errors included (its default
/// `RequestIDHeader`). The Cloudflare edge and TLS-inspecting gateways in front of it do not.
const ROUTER_RESPONSE_HEADER: &str = "x-request-id";

type Body2 = BoxBody<Bytes, Box<dyn std::error::Error + Send + Sync>>;
/// An upstream response body as it arrived, as read back whole after inspecting a 400, or as the
/// frames read while inspecting it followed by the rest.
type UpstreamBody = Either<Incoming, Either<Full<Bytes>, Prefixed<Incoming>>>;
type HttpsClient = Client<hyper_rustls::HttpsConnector<HttpConnector>, Body2>;

/// Once the buffering limit is crossed, replay every frame already read and stream the rest.
/// Retain frames rather than copying a potentially large prefix (including any trailers).
struct Prefixed<B> {
    prefix: std::collections::VecDeque<Frame<Bytes>>,
    rest: B,
}

impl<B: Body<Data = Bytes> + Unpin> Body for Prefixed<B> {
    type Data = Bytes;
    type Error = B::Error;

    fn poll_frame(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        if let Some(frame) = self.prefix.pop_front() {
            Poll::Ready(Some(Ok(frame)))
        } else {
            Pin::new(&mut self.rest).poll_frame(cx)
        }
    }
}

enum Buffered<B> {
    Complete(Bytes),
    Streaming(Prefixed<B>, u64),
}

async fn buffer_or_stream<B: Body<Data = Bytes> + Unpin>(mut body: B, limit: u64) -> Result<Buffered<B>, B::Error> {
    let mut prefix = std::collections::VecDeque::new();
    let mut len = 0;
    while let Some(frame) = body.frame().await {
        let frame = frame?;
        len += frame.data_ref().map_or(0, |b| b.len() as u64);
        prefix.push_back(frame);
        if len > limit {
            return Ok(Buffered::Streaming(Prefixed { prefix, rest: body }, len));
        }
    }
    // Keep the common, single-frame request zero-copy.
    if prefix.len() == 1 {
        return Ok(Buffered::Complete(prefix.pop_front().unwrap().into_data().unwrap_or_default()));
    }
    let mut bytes = BytesMut::with_capacity(len as usize);
    for frame in prefix {
        if let Ok(data) = frame.into_data() {
            bytes.extend_from_slice(&data);
        }
    }
    Ok(Buffered::Complete(bytes.freeze()))
}

async fn response_headers<T, E: std::fmt::Debug>(request: impl Future<Output = Result<T, E>>, deadline: Duration) -> Result<T, String> {
    tokio::time::timeout(deadline, request).await.map_err(|_| "upstream response headers timed out".to_string())?.map_err(|e| format!("{e:?}"))
}

/// Request body sent upstream as slices of the client's buffer plus the inserted metadata bytes,
/// so an injected body is never copied a second time. Cloning shares the slices.
#[derive(Clone)]
pub struct Chunks {
    parts: std::collections::VecDeque<Bytes>,
    len: u64,
}

impl Chunks {
    pub fn whole(b: Bytes) -> Self {
        let len = b.len() as u64;
        let mut parts = std::collections::VecDeque::new();
        if len > 0 {
            parts.push_back(b);
        }
        Self { parts, len }
    }
    pub fn spliced(src: &Bytes, plan: &crate::json::Plan) -> Self {
        let mut parts = std::collections::VecDeque::with_capacity(plan.len() * 2 + 1);
        let mut pos = 0;
        for (s, e, rep) in plan {
            if *s > pos {
                parts.push_back(src.slice(pos..*s));
            }
            if !rep.is_empty() {
                parts.push_back(Bytes::copy_from_slice(rep));
            }
            pos = *e;
        }
        if pos < src.len() {
            parts.push_back(src.slice(pos..));
        }
        let len = parts.iter().map(|b| b.len() as u64).sum();
        Self { parts, len }
    }
    pub fn len(&self) -> u64 {
        self.len
    }
}

/// Compression applied to request bodies sent to Router, per the settings file.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Compression {
    Off,
    Zstd,
}

impl Compression {
    fn encoding(self) -> Option<&'static str> {
        match self {
            Compression::Off => None,
            Compression::Zstd => Some("zstd"),
        }
    }
}

/// Compression is on unless `"upstream_compression"` opts out with `"off"` or `false`. No key, null,
/// or `"zstd"` means zstd. Any other value also turns it off: a value someone wrote but the agent
/// cannot read, such as a typo or an unsupported codec, is more likely an attempt to change the
/// default than to keep it.
fn upstream_compression(settings: Option<&serde_json::Value>) -> Compression {
    match settings.and_then(|v| v.get("upstream_compression")) {
        None | Some(serde_json::Value::Null) => Compression::Zstd,
        Some(serde_json::Value::String(s)) if s == "zstd" => Compression::Zstd,
        Some(_) => Compression::Off,
    }
}

/// A value that turns compression off without saying so, such as a typo or an unsupported codec.
fn unrecognised_compression(settings: Option<&serde_json::Value>) -> Option<String> {
    match settings?.get("upstream_compression")? {
        serde_json::Value::Null | serde_json::Value::Bool(false) => None,
        serde_json::Value::String(s) if s == "zstd" || s == "off" => None,
        other => Some(other.to_string().chars().take(40).collect()),
    }
}

/// Whether a buffered request body may go to Router compressed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CompressionEligibility {
    /// Not a JSON POST to an inference route, or a body the client already encoded, which is
    /// forwarded as it came. Its log line carries no compression fields.
    NotCandidate,
    /// A candidate under `COMPRESS_MIN_BYTES`.
    Small,
    Eligible,
}

fn eligibility(method: &Method, path: &str, headers: &HeaderMap, len: u64) -> CompressionEligibility {
    let candidate = *method == Method::POST
        && COMPRESS_PATH_SUFFIXES.iter().any(|s| path.ends_with(s))
        && !headers.contains_key("content-encoding")
        && headers.get("content-type").and_then(|v| v.to_str().ok()).is_some_and(|ct| ct.to_ascii_lowercase().contains("json"));
    match (candidate, len >= COMPRESS_MIN_BYTES) {
        (false, _) => CompressionEligibility::NotCandidate,
        (true, false) => CompressionEligibility::Small,
        (true, true) => CompressionEligibility::Eligible,
    }
}

/// `compression_outcome` in the request log, for a candidate request while compression is on.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CompressionVerdict {
    Compressed,
    Small,
    /// The frame was no smaller than the body, which went as it was.
    NotSmaller,
    /// The encoder failed, and the body went as it was.
    Error,
    /// The compressed attempt was refused and the body sent again uncompressed.
    ResentPlain,
}

impl CompressionVerdict {
    fn as_str(self) -> &'static str {
        match self {
            CompressionVerdict::Compressed => "compressed",
            CompressionVerdict::Small => "small",
            CompressionVerdict::NotSmaller => "not_smaller",
            CompressionVerdict::Error => "error",
            CompressionVerdict::ResentPlain => "resent_plain",
        }
    }
}

/// The frame to send, or the outcome that sends the body as it is.
fn usable_frame<E>(out: Result<std::io::Result<Vec<u8>>, E>, raw_len: u64) -> Result<Vec<u8>, CompressionVerdict> {
    match out {
        Ok(Ok(frame)) if (frame.len() as u64) < raw_len => Ok(frame),
        Ok(Ok(_)) => Err(CompressionVerdict::NotSmaller),
        _ => Err(CompressionVerdict::Error),
    }
}

/// One zstd frame that records the body's size, so Router can size its decoder.
fn zstd_compress(body: &Chunks) -> std::io::Result<Vec<u8>> {
    use std::io::Write;
    let mut enc = zstd::stream::write::Encoder::new(Vec::with_capacity(body.len() as usize / 2), ZSTD_LEVEL)?;
    enc.include_contentsize(true)?;
    enc.set_pledged_src_size(Some(body.len()))?;
    for part in &body.parts {
        enc.write_all(part)?;
    }
    enc.finish()
}

/// Why a compressed attempt was sent again uncompressed (`compression_fallback`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ResendUncompressedReason {
    /// Router does not accept this Content-Encoding, or its off switch is on.
    Unsupported415,
    /// Router accepts the coding but could not decode this body.
    Undecodable400,
    /// Router parsed the compressed bytes as JSON: the route does not decode.
    NotJson400,
    /// A 400, 403 or 415 without Router's request id: the edge or a gateway refused the body.
    NotRouter,
}

impl ResendUncompressedReason {
    fn as_str(self) -> &'static str {
        match self {
            ResendUncompressedReason::Unsupported415 => "unsupported_415",
            ResendUncompressedReason::Undecodable400 => "undecodable_400",
            ResendUncompressedReason::NotJson400 => "not_json_400",
            ResendUncompressedReason::NotRouter => "not_router",
        }
    }
}

/// Which of Router's decode messages a 400 body carries, if any.
fn router_decode_400(body: &[u8]) -> Option<ResendUncompressedReason> {
    ROUTER_DECODE_400S.iter().find(|(m, _)| memchr::memmem::find(body, m.as_bytes()).is_some()).map(|(_, reason)| *reason)
}

/// What the answer to a compressed attempt means for that request.
enum CompressedAnswer {
    Relay(Response<UpstreamBody>),
    Resend(ResendUncompressedReason),
}

/// Reads the answer to a compressed body for a refusal of the compression itself. A 400 is read
/// for Router's message only when it is small and not encoded for the client; anything that is
/// not a refusal is relayed, including the bytes read while inspecting it.
async fn check_compressed_answer(resp: Response<Incoming>) -> Result<CompressedAnswer, String> {
    let status = resp.status();
    let h = resp.headers();
    let refusal = matches!(status, StatusCode::BAD_REQUEST | StatusCode::FORBIDDEN | StatusCode::UNSUPPORTED_MEDIA_TYPE);
    if refusal && !h.contains_key(ROUTER_RESPONSE_HEADER) {
        return Ok(CompressedAnswer::Resend(ResendUncompressedReason::NotRouter));
    }
    if status == StatusCode::UNSUPPORTED_MEDIA_TYPE {
        return Ok(CompressedAnswer::Resend(ResendUncompressedReason::Unsupported415));
    }
    let encoded = h.get("content-encoding").is_some_and(|v| !v.as_bytes().trim_ascii().eq_ignore_ascii_case(b"identity"));
    let declared = h.get("content-length").and_then(|v| v.to_str().ok()).and_then(|v| v.trim().parse::<u64>().ok());
    if status != StatusCode::BAD_REQUEST || encoded || declared.is_some_and(|l| l > MAX_INSPECTED_ERROR_BYTES) {
        return Ok(CompressedAnswer::Relay(resp.map(Either::Left)));
    }
    let (parts, body) = resp.into_parts();
    // The same limit the relay puts on an idle upstream.
    match tokio::time::timeout(UPSTREAM_READ_IDLE, buffer_or_stream(body, MAX_INSPECTED_ERROR_BYTES)).await {
        Err(_) => Err("ReadTimeout: upstream read timed out".into()),
        Ok(Err(e)) => Err(format!("RemoteProtocolError: {e}")),
        // A chunked 400 over the limit: the frames already read go first, then the rest.
        Ok(Ok(Buffered::Streaming(body, _))) => Ok(CompressedAnswer::Relay(Response::from_parts(parts, Either::Right(Either::Right(body))))),
        Ok(Ok(Buffered::Complete(bytes))) => match router_decode_400(&bytes) {
            Some(reason) => Ok(CompressedAnswer::Resend(reason)),
            None => Ok(CompressedAnswer::Relay(Response::from_parts(parts, Either::Right(Either::Left(Full::new(bytes)))))),
        },
    }
}

impl Body for Chunks {
    type Data = Bytes;
    type Error = std::convert::Infallible;
    fn poll_frame(mut self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        match self.parts.pop_front() {
            Some(b) => {
                self.len -= b.len() as u64;
                Poll::Ready(Some(Ok(Frame::data(b))))
            }
            None => Poll::Ready(None),
        }
    }
    fn is_end_stream(&self) -> bool {
        self.parts.is_empty()
    }
    fn size_hint(&self) -> http_body::SizeHint {
        http_body::SizeHint::with_exact(self.len)
    }
}

pub struct Server {
    /// Shadow mode: attribute and log, but forward the original body unchanged.
    pub shadow: bool,
    pub port: u16,
    pub version: String,
    pub logger: Logger,
    pub settings_path: Option<PathBuf>,
    pub resolver: RepoResolver,
    pub sessions: SessionMemory,
    /// Per-conversation state so a request only parses the messages added since the last one.
    pub conversations: attr::ConvCache,
    /// RRH_VERIFY_INCREMENTAL: also attribute every incremental request in full and report differences.
    pub verify_incremental: bool,
    pub started_at: SystemTime,
    active_requests: Arc<()>,
    reload_gateway: tokio::sync::Notify,
    /// Test hook (RRH_TEST_UPSTREAM): allowed hosts are sent here instead.
    pub upstream_override: Option<String>,
    /// Background sync, told about agent activity so a new session gets fresh setups soon.
    pub scheduler: Option<Arc<crate::sync::Scheduler>>,
    /// Set once an unrecognised `upstream_compression` value has been reported.
    compression_value_warned: AtomicBool,
    client: HttpsClient,
    extra_hosts: Mutex<(Option<SystemTime>, HashSet<String>)>,
}

impl Server {
    pub fn new(port: u16, log_path: Option<PathBuf>, settings_path: Option<PathBuf>, version: String, scheduler: Option<Arc<crate::sync::Scheduler>>) -> Arc<Server> {
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut http = HttpConnector::new();
        http.enforce_http(false);
        http.set_connect_timeout(Some(Duration::from_secs(15)));
        http.set_nodelay(true);
        // HTTP/2 with Router when it offers it (ALPN): one warm multiplexed connection, and Router
        // answers ~80 ms sooner over h2 than h1.
        let builder = hyper_rustls::HttpsConnectorBuilder::new().with_tls_config(crate::tls::client_config()).https_or_http();
        let https = if std::env::var("RRH_UPSTREAM_HTTP1").is_err() {
            builder.enable_all_versions().wrap_connector(http)
        } else {
            builder.enable_http1().wrap_connector(http)
        };
        let client = Client::builder(hyper_util::rt::TokioExecutor::new())
            .pool_idle_timeout(Duration::from_secs(30))
            .pool_max_idle_per_host(32)
            .pool_timer(hyper_util::rt::TokioTimer::new())
            .build(https);
        Arc::new(Server {
            shadow: std::env::var("RRH_SHADOW").map(|v| v == "1").unwrap_or(false),
            port,
            version,
            logger: Logger::new(log_path),
            settings_path,
            resolver: RepoResolver::default(),
            sessions: SessionMemory::default(),
            conversations: attr::ConvCache::default(),
            verify_incremental: std::env::var("RRH_VERIFY_INCREMENTAL").is_ok_and(|v| v == "1"),
            started_at: SystemTime::now(),
            active_requests: Arc::new(()),
            reload_gateway: tokio::sync::Notify::new(),
            upstream_override: std::env::var("RRH_TEST_UPSTREAM").ok().filter(|s| !s.is_empty()),
            scheduler,
            compression_value_warned: AtomicBool::new(false),
            client,
            extra_hosts: Mutex::new((None, HashSet::new())),
        })
    }

    fn extra_hosts(&self) -> HashSet<String> {
        let Some(p) = &self.settings_path else { return HashSet::new() };
        let Ok(mtime) = std::fs::metadata(p).and_then(|m| m.modified()) else { return HashSet::new() };
        let mut g = self.extra_hosts.lock().unwrap();
        if g.0 != Some(mtime) {
            g.1 = read_extra_hosts(p);
            g.0 = Some(mtime);
        }
        g.1.clone()
    }

    fn upstream_for(&self, netloc: &str) -> Option<String> {
        let up = default_upstream(netloc, &self.extra_hosts())?;
        Some(self.upstream_override.clone().unwrap_or(up))
    }

    #[cfg(test)]
    fn tagging_enabled(&self) -> bool {
        self.request_settings().0
    }

    /// Tagging and upstream compression, from one read of the settings file per request.
    fn request_settings(&self) -> (bool, Compression) {
        let Some(p) = &self.settings_path else { return (true, Compression::Zstd) };
        let v = std::fs::read(p).ok().and_then(|b| serde_json::from_slice::<serde_json::Value>(&b).ok());
        // With a settings file, fail closed: a retained listener must forward without
        // attribution as soon as tagging is disabled, even on existing connections.
        let tagging = v.as_ref().is_some_and(|v| v.get("enabled").and_then(|v| v.as_bool()) == Some(true));
        if let Some(value) = unrecognised_compression(v.as_ref()) {
            if !self.compression_value_warned.swap(true, Ordering::Relaxed) {
                eprintln!("ramp-router-agent: upstream_compression {value} is not \"zstd\" or \"off\"; request bodies go uncompressed until it is corrected or removed");
            }
        }
        (tagging, upstream_compression(v.as_ref()))
    }
}

pub fn read_extra_hosts(p: &std::path::Path) -> HashSet<String> {
    let Ok(text) = std::fs::read(p) else { return HashSet::new() };
    let Ok(v) = serde_json::from_slice::<serde_json::Value>(&text) else { return HashSet::new() };
    v.get("hosts")
        .and_then(|h| h.as_array())
        .map(|a| a.iter().filter_map(|h| h.as_str()).filter(|h| !h.is_empty()).map(|h| h.to_lowercase()).collect())
        .unwrap_or_default()
}

pub fn router_host_allowed(host: &str, extra: &HashSet<String>) -> bool {
    let host = host.to_lowercase();
    let host = host.trim_end_matches('.');
    ROUTER_HOSTS.contains(&host) || host.ends_with(ROUTER_HOST_SUFFIX) || extra.contains(host)
}

/// `/u/<host>/<rest>?q` -> (host, `/<rest>?q`)
pub fn split_upstream_path(path: &str, query: Option<&str>) -> Option<(String, String)> {
    let rest = path.strip_prefix(UPSTREAM_PREFIX)?;
    let (netloc, tail) = rest.split_once('/').unwrap_or((rest, ""));
    if netloc.is_empty() {
        return None;
    }
    let mut up = format!("/{tail}");
    if let Some(q) = query.filter(|q| !q.is_empty()) {
        up.push('?');
        up.push_str(q);
    }
    Some((netloc.to_string(), up))
}

/// urlsplit("https://" + netloc) -> hostname/port, then the allowlist.
pub fn default_upstream(netloc: &str, extra: &HashSet<String>) -> Option<String> {
    let hostport = netloc.rsplit('@').next().unwrap_or(netloc);
    let (host, port) = if let Some(rest) = hostport.strip_prefix('[') {
        let (h, after) = rest.split_once(']')?;
        let port = after.strip_prefix(':');
        (h.to_string(), port)
    } else {
        match hostport.rsplit_once(':') {
            Some((h, p)) => (h.to_string(), Some(p)),
            None => (hostport.to_string(), None),
        }
    };
    let port: Option<u16> = match port {
        None | Some("") => None,
        Some(p) => {
            if !p.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            Some(p.parse::<u32>().ok().filter(|&v| v <= 65535)? as u16)
        }
    };
    let host = host.to_lowercase();
    if host.is_empty() || !router_host_allowed(&host, extra) {
        return None;
    }
    Some(match port {
        Some(p) if p != 0 => format!("https://{host}:{p}"),
        _ => format!("https://{host}"),
    })
}

fn full(b: impl Into<Bytes>) -> Body2 {
    Full::new(b.into()).map_err(|never| match never {}).boxed()
}

fn json_response(status: StatusCode, body: String, close: bool) -> Response<Body2> {
    let mut r = Response::new(full(body.clone()));
    *r.status_mut() = status;
    let h = r.headers_mut();
    h.insert("content-type", HeaderValue::from_static("application/json"));
    h.insert("content-length", HeaderValue::from(body.len()));
    if close {
        h.insert("connection", HeaderValue::from_static("close"));
    }
    r
}

fn error_json(message: &str) -> String {
    json!({"error": {"message": message}}).to_string()
}

/// Per-connection state: the calling process is looked up once per connection.
pub struct Conn {
    pub peer: std::net::SocketAddr,
    tls_port: Option<u16>,
    client: Mutex<Option<(i64, String)>>,
}

impl Conn {
    pub fn new(peer: std::net::SocketAddr) -> Arc<Conn> {
        Arc::new(Conn { peer, tls_port: None, client: Mutex::new(None) })
    }
}

struct AttrCtx<'a> {
    server: &'a Server,
    conn: &'a Conn,
    headers: &'a HeaderMap,
}

impl attr::Ctx for AttrCtx<'_> {
    fn header(&self, name: &str) -> Option<String> {
        self.headers.get(name).map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned())
    }
    fn calling_process(&self, att: &mut Attribution) -> Option<String> {
        let mut c = self.conn.client.lock().unwrap();
        if c.is_none() {
            *c = process::find(self.conn.tls_port.unwrap_or(self.server.port), self.conn.peer.port());
        }
        let (pid, cmd) = c.clone()?;
        att.client_pid = Some(pid);
        att.client_command = Some(cmd);
        drop(c);
        process::cwd(pid)
    }
    fn resolver(&self) -> &RepoResolver {
        &self.server.resolver
    }
    fn session_get(&self, id: &str) -> Option<(Resolved, String)> {
        self.server.sessions.get(id)
    }
    fn session_put(&self, id: &str, v: (Resolved, String)) {
        self.server.sessions.put(id, v.0, v.1)
    }
}

#[derive(Default)]
pub struct AttrOut {
    pub attribution: Attribution,
    pub plan: Option<crate::json::Plan>,
    pub incremental: bool,
    pub mismatch: Option<String>,
}

/// Attribution + injection plan for one model request; never fails the request. `conversations`
/// None disables the incremental path (every request parsed in full).
pub fn attribute_body(body: &[u8], ctx: &mut dyn attr::Ctx, conversations: Option<&attr::ConvCache>, verify: bool) -> AttrOut {
    let empty = attr::ConvCache::default();
    let failed = |name: &str| AttrOut { attribution: Attribution { error: Some(format!("attribution_failed:{name}")), ..Default::default() }, ..Default::default() };
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| attr::attribute_bytes(body, ctx, conversations.unwrap_or(&empty), verify))) {
        Ok(Ok(r)) => AttrOut { attribution: r.attribution, plan: r.plan, incremental: r.incremental, mismatch: r.mismatch },
        Ok(Err(name)) => failed(name),
        Err(_) => failed("panic"),
    }
}

struct LogCtx {
    server: Arc<Server>,
    _active_request: Arc<()>,
    started: Instant,
    method: String,
    path: String,
    model_call: bool,
    status: Option<u16>,
    attribution_ms: f64,
    gateway_client: Option<String>,
    user_agent: String,
    body_bytes: usize,
    wire_bytes: usize,
    encoding: Option<&'static str>,
    compress_ms: Option<f64>,
    compression_fallback: Option<&'static str>,
    /// None when compression is off or the request is not a candidate.
    compression_outcome: Option<CompressionVerdict>,
    injected: bool,
    skipped: Option<String>,
    attribution: Attribution,
}

impl LogCtx {
    fn emit(self, upstream_error: Option<String>) {
        let latency = (self.started.elapsed().as_secs_f64() * 1000.0).round() as i64;
        let serde_json::Value::Object(mut f) = json!({
            "ts": log::timestamp(), "method": self.method, "path": self.path, "model_call": self.model_call,
            "status": self.status, "latency_ms": latency, "attribution_ms": self.attribution_ms,
            "gateway_client": self.gateway_client, "user_agent": self.user_agent, "body_bytes": self.body_bytes,
            "wire_bytes": self.wire_bytes, "encoding": self.encoding, "compress_ms": self.compress_ms, "compression_fallback": self.compression_fallback,
            "compression_outcome": self.compression_outcome.map(CompressionVerdict::as_str), "injected": self.injected, "skipped": self.skipped, "upstream_error": upstream_error,
        }) else { unreachable!() };
        // Without compression on for a candidate request these say nothing that body_bytes does not.
        if self.compression_outcome.is_none() {
            for k in ["wire_bytes", "encoding", "compress_ms", "compression_fallback", "compression_outcome"] {
                f.remove(k);
            }
        }
        log::attribution_fields(&self.attribution, &mut f);
        self.server.logger.event(f);
    }
}

/// Upstream body relayed frame by frame; logs the request when the stream ends, fails, or the
/// client goes away. Enforces the upstream read-idle timeout.
struct Relay {
    inner: UpstreamBody,
    log: Option<LogCtx>,
    idle: Pin<Box<tokio::time::Sleep>>,
    /// frames since the idle timer was last armed; the clock is only read when the timer fires
    frames: u64,
}

impl Body for Relay {
    type Data = Bytes;
    type Error = Box<dyn std::error::Error + Send + Sync>;
    fn poll_frame(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let this = &mut *self;
        match Pin::new(&mut this.inner).poll_frame(cx) {
            Poll::Ready(Some(Ok(f))) => {
                this.frames += 1;
                // A body with a known length can end on its last data frame; hyper then drops the
                // body without polling for `None`, which must not be logged as a disconnect.
                if this.inner.is_end_stream() {
                    if let Some(l) = this.log.take() {
                        l.emit(None);
                    }
                }
                Poll::Ready(Some(Ok(f)))
            }
            Poll::Ready(Some(Err(e))) => {
                if let Some(l) = this.log.take() {
                    l.emit(Some(format!("RemoteProtocolError: {e}").chars().take(300).collect()));
                }
                Poll::Ready(Some(Err(e)))
            }
            Poll::Ready(None) => {
                if let Some(l) = this.log.take() {
                    l.emit(None);
                }
                Poll::Ready(None)
            }
            Poll::Pending => {
                while this.idle.as_mut().poll(cx).is_ready() {
                    if this.frames > 0 {
                        // data arrived since the timer was armed: not idle, re-arm and keep waiting
                        this.frames = 0;
                        this.idle.as_mut().reset(tokio::time::Instant::now() + UPSTREAM_READ_IDLE);
                        continue;
                    }
                    if let Some(l) = this.log.take() {
                        l.emit(Some("ReadTimeout: upstream read timed out".into()));
                    }
                    return Poll::Ready(Some(Err("upstream read timed out".into())));
                }
                Poll::Pending
            }
        }
    }
    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }
    fn size_hint(&self) -> http_body::SizeHint {
        self.inner.size_hint()
    }
}

impl Drop for Relay {
    fn drop(&mut self) {
        if let Some(l) = self.log.take() {
            if self.inner.is_end_stream() {
                l.emit(None);
            } else {
                l.emit(Some("BrokenPipeError: client went away".into()));
            }
        }
    }
}

use std::future::Future;

fn local_host_header(h: &HeaderMap) -> bool {
    let host = h.get("host").map(|v| String::from_utf8_lossy(v.as_bytes()).trim().to_lowercase()).unwrap_or_default();
    let name = host.split(':').next().unwrap_or("");
    name == "127.0.0.1" || name == "localhost"
}

/// The harness session a request belongs to, from the headers each harness sends.
fn session_of(h: &HeaderMap) -> Option<String> {
    let get = |n: &str| h.get(n).and_then(|v| v.to_str().ok()).filter(|v| !v.is_empty()).map(String::from);
    get("x-claude-code-session-id")
        .or_else(|| {
            let md: serde_json::Value = serde_json::from_str(&get("x-codex-turn-metadata")?).ok()?;
            md.get("session_id").and_then(|s| s.as_str()).map(String::from)
        })
        .or_else(|| get("x-opencode-session-id"))
        .or_else(|| get("x-session-id"))
}

/// HMAC-SHA256, using the fixed-size, user-private health key. Only the proof is sent over HTTP.
fn health_proof(token: &[u8], message: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    let mut inner = [0x36; 64];
    let mut outer = [0x5c; 64];
    for (i, &b) in token.iter().enumerate() {
        inner[i] ^= b;
        outer[i] ^= b;
    }
    let mut hash = Sha256::new();
    hash.update(inner);
    hash.update(message);
    let digest = hash.finalize();
    let mut hash = Sha256::new();
    hash.update(outer);
    hash.update(digest);
    format!("{:x}", hash.finalize())
}

fn health(server: &Server, headers: &HeaderMap) -> Response<Body2> {
    let up = server.started_at.elapsed().map(|d| d.as_secs()).unwrap_or(0);
    let proof = (|| {
        let nonce = headers.get("x-ramp-health-challenge")?.to_str().ok()?;
        if nonce.len() != 64 || !nonce.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        let path = server.settings_path.as_ref()?.with_file_name("router-agent-health-token");
        let token = crate::auth::read_private(&path)?;
        if token.len() != 64 || !token.iter().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        // Bind the proof to this listener, so a different port cannot relay the challenge.
        Some(health_proof(&token, format!("{SERVICE_NAME}:{}:{nonce}", server.port).as_bytes()))
    })();
    let body = json!({
        "ok": true, "service": SERVICE_NAME, "version": server.version, "pid": std::process::id(), "uptime_seconds": up,
        "active_requests": Arc::strong_count(&server.active_requests) - 1,
        "requests_seen": server.logger.requests_seen.load(Ordering::Relaxed), "implementation": "rust", "tls_trust": crate::tls::trust_source(), "sync": server.scheduler.is_some(),
        "attribution_sources": server.logger.attribution_sources.lock().unwrap().clone(),
        "harnesses": server.logger.harnesses.lock().unwrap().clone(),
        "health_proof": proof, "local_auth": true, "codex_gateway_tls": true,
        "upstream_compression": server.request_settings().1.encoding().unwrap_or("off"),
    });
    json_response(StatusCode::OK, body.to_string(), false)
}

fn not_implemented(method: &Method) -> Response<Body2> {
    let body = error_json(&format!("unsupported method {}", method.as_str()));
    let mut r = json_response(StatusCode::NOT_IMPLEMENTED, body, true);
    if method == Method::HEAD {
        *r.body_mut() = full(Bytes::new());
    }
    r
}

pub async fn handle(server: Arc<Server>, conn: Arc<Conn>, req: Request<Incoming>) -> Result<Response<Body2>, std::convert::Infallible> {
    // The owner lookup matches 127.0.0.1 socket tuples. Other loopback aliases
    // can reuse a same-user connection's source port and must never reach it.
    if conn.peer.ip() != std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST) {
        return Ok(json_response(StatusCode::FORBIDDEN, error_json("the Ramp Router agent only accepts 127.0.0.1 peers"), true));
    }
    let started = Instant::now();
    let method = req.method().clone();
    let path_only = req.uri().path().to_string();
    if method == Method::GET && path_only == HEALTH_PATH {
        if conn.tls_port.is_none() && req.headers().contains_key("x-ramp-health-challenge") {
            server.reload_gateway.notify_one();
        }
        return Ok(health(&server, req.headers()));
    }
    // HEAD (Claude Code's connectivity probe) is answered locally: Router returns 404 for it anyway,
    // and forwarding only adds a round trip to startup.
    let proxied = matches!(method, Method::GET | Method::POST | Method::PUT | Method::PATCH | Method::DELETE);
    if !proxied {
        return Ok(not_implemented(&method));
    }
    let target = split_upstream_path(&path_only, req.uri().query());
    let upstream = target.as_ref().and_then(|t| server.upstream_for(&t.0));
    let browser = req.headers().contains_key("origin"); // never serve web pages (CSRF, DNS rebinding)
    if !local_host_header(req.headers()) || target.is_none() || upstream.is_none() || browser {
        let status = if target.is_some() { StatusCode::FORBIDDEN } else { StatusCode::NOT_FOUND };
        return Ok(json_response(status, error_json("the Ramp Router agent only forwards to Router"), true));
    }
    let (upstream_host, upstream_path) = target.unwrap();
    let upstream = upstream.unwrap();
    // Authenticate before reading bodies, resolving paths, or forwarding any
    // request. An intercepted local token is not usable by another OS user.
    let gateway = req.headers().contains_key("x-gateway-key");
    if gateway != conn.tls_port.is_some() {
        return Ok(json_response(StatusCode::UNAUTHORIZED, error_json("Codex gateway requires the HTTPS listener"), true));
    }
    let token = if gateway {
        let path = upstream_path.split('?').next().unwrap_or("");
        if !matches!((&method, path), (&Method::GET, "/v1/models") | (&Method::POST, "/v1/responses"))
            || req.headers().get_all("x-gateway-key").iter().count() != 1
            || req.headers().get_all("authorization").iter().count() != 1
        {
            return Ok(json_response(StatusCode::UNAUTHORIZED, error_json("invalid Codex gateway request"), true));
        }
        req.headers().get("x-gateway-key").and_then(|h| h.to_str().ok())
    } else {
        req.headers().get("authorization").and_then(|h| h.to_str().ok())
            .and_then(|h| h.strip_prefix("Bearer "))
    }.unwrap_or("").to_owned();
    let active_request = server.active_requests.clone();
    let auth_server = server.clone();
    let peer_port = conn.peer.port();
    let local_port = conn.tls_port.unwrap_or(auth_server.port);
    let authorization = tokio::task::spawn_blocking(move || {
        if !process::same_user(local_port, peer_port) {
            return None;
        }
        crate::auth::upstream_authorization(auth_server.settings_path.as_deref()?, &token, &upstream_host)
    }).await.ok().flatten();
    let Some(authorization) = authorization else {
        return Ok(json_response(StatusCode::UNAUTHORIZED, error_json("invalid local Router credential or unverified peer; run ramp router configure"), true));
    };
    let (parts, incoming) = req.into_parts();
    let headers = parts.headers;
    let up_path_only = upstream_path.split('?').next().unwrap_or("").to_string();
    let model_call = method == Method::POST && MODEL_PATH_SUFFIXES.iter().any(|s| up_path_only.ends_with(s));
    if let (true, Some(s)) = (model_call, &server.scheduler) {
        s.activity(session_of(&headers).as_deref());
    }

    let declared_len: Option<u64> = headers.get("content-length").and_then(|v| v.to_str().ok()).and_then(|v| v.trim().parse().ok());
    let (tagging_enabled, compression) = server.request_settings();
    let stream_through = declared_len.is_some_and(|l| l > MAX_BUFFERED_BODY_BYTES) || !tagging_enabled;

    let mut log_ctx = LogCtx {
        server: server.clone(),
        _active_request: active_request,
        started,
        method: method.as_str().to_string(),
        path: up_path_only.clone(),
        model_call,
        status: None,
        attribution_ms: 0.0,
        gateway_client: headers.get("x-gateway-client").map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned()),
        user_agent: headers.get("user-agent").map(|v| String::from_utf8_lossy(v.as_bytes()).chars().take(120).collect()).unwrap_or_default(),
        body_bytes: 0,
        wire_bytes: 0,
        encoding: None,
        compress_ms: None,
        compression_fallback: None,
        compression_outcome: None,
        injected: false,
        skipped: None,
        attribution: Attribution::default(),
    };

    // upstream request: client headers minus hop-by-hop; identity encoding unless the client asked
    let up_uri = format!("{upstream}{upstream_path}");
    let mut up = HeaderMap::with_capacity(headers.len() + 4);
    for (name, value) in headers.iter() {
        let n = name.as_str();
        if HOP_BY_HOP.contains(&n) || matches!(n, "accept-encoding" | "authorization" | "x-api-key" | "x-gateway-key") {
            continue;
        }
        up.append(name, value.clone());
    }
    if gateway {
        // Router accepts a Bearer prefix on X-Gateway-Key. OAuth stays in Authorization.
        up.insert("x-gateway-key", authorization);
        up.insert("authorization", headers["authorization"].clone());
    } else {
        up.insert("authorization", authorization);
    }
    let ae = headers.get("accept-encoding").cloned().unwrap_or(HeaderValue::from_static("identity"));
    up.insert("accept-encoding", ae);
    let client_encoded = headers.get("content-encoding").is_some_and(|v| !v.as_bytes().eq_ignore_ascii_case(b"identity"));

    let buffered = if stream_through {
        Buffered::Streaming(Prefixed { prefix: Default::default(), rest: incoming }, 0)
    } else {
        match buffer_or_stream(incoming, MAX_BUFFERED_BODY_BYTES).await {
            Ok(b) => b,
            Err(e) => {
                log_ctx.emit(Some(format!("ClientDisconnected: {e}")));
                return Ok(json_response(StatusCode::BAD_REQUEST, error_json("could not read the request body"), true));
            }
        }
    };
    // The identity body, kept while a compressed copy is in flight so it can be resent once.
    let mut identity: Option<Chunks> = None;
    let upstream_body = match buffered {
        Buffered::Streaming(body, received) => {
            log_ctx.skipped = Some(if tagging_enabled { "body_too_large" } else { "tagging_disabled" }.into());
            log_ctx.body_bytes = declared_len.unwrap_or(received) as usize;
            log_ctx.wire_bytes = log_ctx.body_bytes;
            if let Some(len) = declared_len {
                up.insert("content-length", HeaderValue::from(len));
            }
            body.map_err(|e| -> Box<dyn std::error::Error + Send + Sync> { Box::new(e) }).boxed()
        }
        Buffered::Complete(body) => {
            let mut upstream_body: Option<Chunks> = None;
            if model_call {
                let ct = headers.get("content-type").map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned()).unwrap_or_default();
                if !ct.contains("json") {
                    log_ctx.skipped = Some("not_json".into());
                } else if client_encoded {
                    // Compressed JSON cannot be read or spliced; it goes upstream as it came.
                    log_ctx.skipped = Some("content_encoded".into());
                } else {
                    let t0 = Instant::now();
                    let srv = server.clone();
                    let cn = conn.clone();
                    let hdrs = headers.clone();
                    let b2 = body.clone();
                    let r = tokio::task::spawn_blocking(move || {
                        // Peer ownership was checked before credential lookup and forwarding.
                        let mut ctx = AttrCtx { server: &srv, conn: &cn, headers: &hdrs };
                        attribute_body(&b2, &mut ctx, Some(&srv.conversations), srv.verify_incremental)
                    })
                    .await
                    .unwrap_or_else(|_| AttrOut { attribution: Attribution { error: Some("attribution_failed:panic".into()), ..Default::default() }, ..Default::default() });
                    if let Some(m) = &r.mismatch {
                        eprintln!("rrh-verify mismatch path={up_path_only}: {m}");
                    }
                    if let Some(plan) = r.plan {
                        if server.shadow {
                            log_ctx.skipped = Some("shadow".into());
                        } else {
                            upstream_body = Some(Chunks::spliced(&body, &plan));
                            log_ctx.injected = true;
                        }
                    }
                    log_ctx.attribution = r.attribution;
                    log_ctx.attribution_ms = (t0.elapsed().as_secs_f64() * 10_000.0).round() / 10.0;
                }
            }
            let upstream_body = upstream_body.unwrap_or_else(|| Chunks::whole(body));
            let raw_len = upstream_body.len();
            log_ctx.body_bytes = raw_len as usize;
            log_ctx.wire_bytes = raw_len as usize;
            let mut compressed = None;
            if let Some(encoding) = compression.encoding().filter(|_| !server.shadow) {
                match eligibility(&method, &up_path_only, &headers, raw_len) {
                    CompressionEligibility::NotCandidate => {}
                    CompressionEligibility::Small => log_ctx.compression_outcome = Some(CompressionVerdict::Small),
                    CompressionEligibility::Eligible => {
                        let t0 = Instant::now();
                        let source = upstream_body.clone();
                        let out = tokio::task::spawn_blocking(move || zstd_compress(&source)).await;
                        log_ctx.compress_ms = Some((t0.elapsed().as_secs_f64() * 10_000.0).round() / 10.0);
                        // A body that does not shrink, or that the encoder fails on, goes as it is.
                        match usable_frame(out, raw_len) {
                            Ok(c) => {
                                log_ctx.compression_outcome = Some(CompressionVerdict::Compressed);
                                compressed = Some((encoding, c));
                            }
                            Err(verdict) => log_ctx.compression_outcome = Some(verdict),
                        }
                    }
                }
            }
            match compressed {
                Some((encoding, c)) => {
                    log_ctx.encoding = Some(encoding);
                    log_ctx.wire_bytes = c.len();
                    up.insert("content-encoding", HeaderValue::from_static(encoding));
                    up.insert("content-length", HeaderValue::from(c.len()));
                    identity = Some(upstream_body);
                    full(c)
                }
                None => {
                    up.insert("content-length", HeaderValue::from(raw_len));
                    upstream_body.map_err(|never| match never {}).boxed()
                }
            }
        }
    };
    let send = |headers: HeaderMap, body: Body2| {
        let server = server.clone();
        let request = Request::builder().method(method.clone()).uri(&up_uri).body(body).map(|mut r| {
            *r.headers_mut() = headers;
            r
        });
        async move {
            match request {
                Ok(r) => response_headers(server.client.request(r), UPSTREAM_HEADER_TIMEOUT).await,
                Err(e) => Err(e.to_string()),
            }
        }
    };
    let first = send(up.clone(), upstream_body).await;
    let response = match (identity, first) {
        (Some(identity), Ok(r)) => {
            let status = r.status();
            match check_compressed_answer(r).await {
                Err(e) => {
                    log_ctx.status = Some(status.as_u16());
                    log_ctx.emit(Some(e.chars().take(300).collect()));
                    return Ok(json_response(StatusCode::BAD_GATEWAY, error_json("Router could not be reached"), true));
                }
                Ok(CompressedAnswer::Relay(r)) => Ok(r),
                // Send the body once more as it was, and relay whatever that gets. Router and the
                // edge in front of it refuse these before any provider sees the request, so the
                // resend repeats no work. Nothing is remembered: the next eligible body is
                // compressed again, so Router's off switch for compressed bodies takes effect and
                // reverses on the next request.
                Ok(CompressedAnswer::Resend(reason)) => {
                    log_ctx.encoding = None;
                    log_ctx.compression_fallback = Some(reason.as_str());
                    log_ctx.compression_outcome = Some(CompressionVerdict::ResentPlain);
                    log_ctx.wire_bytes = identity.len() as usize;
                    up.remove("content-encoding");
                    up.insert("content-length", HeaderValue::from(identity.len()));
                    let resent = send(up, identity.map_err(|never| match never {}).boxed()).await;
                    resent.map(|r| r.map(Either::Left))
                }
            }
        }
        (_, first) => first.map(|r| r.map(Either::Left)),
    };

    let t_upstream_headers = started.elapsed();
    let resp = match response {
        Ok(r) => {
            if std::env::var("RRH_DEBUG").is_ok() {
                let arrival_unix_ms = SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0) - started.elapsed().as_millis();
                eprintln!("rrh-debug arrival_unix_ms={arrival_unix_ms} run={} path={} version={:?} status={} upstream_headers_ms={:.1} attribution_ms={:.2} body_bytes={}",
                    headers.get("x-bench-run").and_then(|v| v.to_str().ok()).unwrap_or("-"), up_path_only, r.version(), r.status().as_u16(), t_upstream_headers.as_secs_f64() * 1000.0, log_ctx.attribution_ms, log_ctx.body_bytes);
            }
            r
        }
        Err(e) => {
            log_ctx.emit(Some(format!("ConnectError: {e}").chars().take(300).collect()));
            return Ok(json_response(StatusCode::BAD_GATEWAY, error_json("Router could not be reached"), true));
        }
    };
    let (rparts, rbody) = resp.into_parts();
    let status = rparts.status;
    log_ctx.status = Some(status.as_u16());
    let mut out = Response::builder().status(status);
    for (name, value) in rparts.headers.iter() {
        if HOP_BY_HOP.contains(&name.as_str()) {
            continue;
        }
        out = out.header(name, value);
    }
    let no_body = status == StatusCode::NO_CONTENT || status == StatusCode::NOT_MODIFIED || status.is_informational();
    if let (false, Some(len)) = (no_body, rparts.headers.get("content-length")) {
        out = out.header(HeaderName::from_static("content-length"), len);
    }
    let relay = Relay { inner: rbody, log: Some(log_ctx), idle: Box::pin(tokio::time::sleep(UPSTREAM_READ_IDLE)), frames: 0 };
    Ok(out.body(relay.boxed()).unwrap_or_else(|_| json_response(StatusCode::BAD_GATEWAY, error_json("Router could not be reached"), true)))
}

/// Accept HTTP/1.1 connections until `shutdown` becomes `true`, then stop
/// accepting and wait up to `drain_timeout` for in-flight requests (including
/// active streaming responses) to finish while closing idle keep-alive sockets.
async fn wait_shutdown(rx: &mut tokio::sync::watch::Receiver<bool>) {
    let _ = rx.wait_for(|&v| v).await;
}

pub async fn serve_listener(
    listener: tokio::net::TcpListener,
    inherited_gateway: Option<tokio::net::TcpListener>,
    server: Arc<Server>,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
    drain_timeout: Duration,
) {
    let (drain_tx, mut drain_rx) = tokio::sync::mpsc::channel::<()>(1);
    use crate::codex_tls::Gateway;
    let mut gateway = None;
    Gateway::refresh(server.settings_path.as_deref(), &mut gateway, inherited_gateway).await;
    loop {
        let (accepted, tls) = tokio::select! {
            _ = wait_shutdown(&mut shutdown) => break,
            _ = server.reload_gateway.notified() => {
                Gateway::refresh(server.settings_path.as_deref(), &mut gateway, None).await;
                continue;
            }
            res = listener.accept() => (res, None),
            res = async {
                match &gateway {
                    Some(g) => (g.socket.accept().await, Some((g.port, g.acceptor.clone()))),
                    None => std::future::pending().await,
                }
            } => res,
        };
        let (stream, peer) = match accepted {
            Ok(v) => v,
            Err(e) => {
                eprintln!("ramp-router-agent: accept failed: {e}");
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            },
        };
        let _ = stream.set_nodelay(true);
        let server = server.clone();
        let mut conn_shutdown = shutdown.clone();
        let conn_guard = drain_tx.clone();
        tokio::spawn(async move {
            let _guard = conn_guard;
            let conn = Arc::new(Conn {
                peer,
                tls_port: tls.as_ref().map(|(port, _)| *port),
                client: Mutex::new(None),
            });
            let io = if let Some((_, acceptor)) = tls {
                let Ok(Ok(secure)) = tokio::time::timeout(Duration::from_secs(5), acceptor.accept(stream)).await else { return };
                hyper_util::rt::TokioIo::new(tokio_util::either::Either::Right(secure))
            } else {
                hyper_util::rt::TokioIo::new(tokio_util::either::Either::Left(stream))
            };
            let svc = hyper::service::service_fn(move |req| handle(server.clone(), conn.clone(), req));
            let mut http = std::pin::pin!(
                hyper::server::conn::http1::Builder::new()
                    .keep_alive(true)
                    .serve_connection(io, svc)
            );
            let draining = tokio::select! {
                _ = http.as_mut() => false,
                _ = async { let _ = conn_shutdown.wait_for(|&v| v).await; } => true,
            };
            if draining {
                http.as_mut().graceful_shutdown();
                let _ = http.await;
            }
        });
    }
    drop(listener);
    drop(gateway);
    drop(drain_tx);
    let _ = tokio::time::timeout(drain_timeout, drain_rx.recv()).await;
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::VecDeque;
    use std::sync::atomic::AtomicUsize;

    struct Frames {
        frames: VecDeque<Result<Frame<Bytes>, std::io::Error>>,
        polls: Arc<AtomicUsize>,
    }

    impl Body for Frames {
        type Data = Bytes;
        type Error = std::io::Error;
        fn poll_frame(mut self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
            self.polls.fetch_add(1, Ordering::Relaxed);
            Poll::Ready(self.frames.pop_front())
        }
    }

    fn frames() -> Frames {
        let mut trailers = HeaderMap::new();
        trailers.insert("x-trailer", HeaderValue::from_static("kept"));
        Frames {
            frames: VecDeque::from([
                Ok(Frame::data(Bytes::from_static(b"abcd"))),
                Ok(Frame::data(Bytes::from_static(b"efgh"))),
                Ok(Frame::data(Bytes::from_static(b"ijkl"))),
                Ok(Frame::trailers(trailers)),
            ]),
            polls: Arc::new(AtomicUsize::new(0)),
        }
    }

    #[tokio::test]
    async fn chunked_body_crossing_limit_streams_prefix_and_unread_frames() {
        let body = frames();
        let polls = body.polls.clone();
        let Buffered::Streaming(body, received) = buffer_or_stream(body, 4).await.unwrap() else { panic!("buffer limit not enforced") };
        assert_eq!(received, 8);
        assert_eq!(polls.load(Ordering::Relaxed), 2); // remainder has not been read
        let collected = body.collect().await.unwrap();
        assert_eq!(collected.trailers().unwrap()["x-trailer"], "kept");
        assert_eq!(collected.to_bytes(), "abcdefghijkl");
    }

    #[tokio::test]
    async fn body_at_limit_is_buffered_and_errors_propagate() {
        let Buffered::Complete(bytes) = buffer_or_stream(frames(), 12).await.unwrap() else { panic!("exact limit should fit") };
        assert_eq!(bytes, "abcdefghijkl");
        let mut body = frames();
        body.frames.push_front(Err(std::io::Error::other("client disconnected")));
        assert!(buffer_or_stream(body, 12).await.is_err());
        let mut body = frames();
        body.frames.push_back(Err(std::io::Error::other("client disconnected")));
        let Buffered::Streaming(body, _) = buffer_or_stream(body, 4).await.unwrap() else { panic!() };
        assert!(body.collect().await.is_err());
    }

    #[tokio::test]
    async fn response_headers_have_a_deadline() {
        let deadline = Duration::from_millis(5);
        let stalled = std::future::pending::<Result<(), std::io::Error>>();
        assert_eq!(response_headers(stalled, deadline).await.unwrap_err(), "upstream response headers timed out");
        assert_eq!(response_headers(async { Ok::<_, std::io::Error>(42) }, deadline).await.unwrap(), 42);
        assert!(response_headers(async { Err::<(), _>("connect failed") }, deadline).await.unwrap_err().contains("connect failed"));
    }

    #[test]
    fn health_hmac_matches_rfc4231() {
        assert_eq!(health_proof(&[0x0b; 20], b"Hi There"), "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7");
    }

    #[test]
    fn retained_listener_observes_tagging_disabled_without_restart() {
        let path = std::env::temp_dir().join(format!("rrh-settings-{}.json", std::process::id()));
        std::fs::write(&path, br#"{"enabled":true}"#).unwrap();
        let server = Server::new(0, None, Some(path.clone()), "test".into(), None);
        assert!(server.tagging_enabled());
        std::fs::write(&path, br#"{"enabled":false,"keep_listening":true}"#).unwrap();
        assert!(!server.tagging_enabled());
        std::fs::write(&path, b"bad json").unwrap();
        assert!(!server.tagging_enabled());
        std::fs::remove_file(path).unwrap();
        assert!(!server.tagging_enabled());
    }

    #[test]
    fn upstream_compression_is_zstd_unless_turned_off() {
        let parse = |v: &str| upstream_compression(Some(&serde_json::from_str(v).unwrap()));
        // An unreadable settings file says nothing, so the default applies.
        assert_eq!(upstream_compression(None), Compression::Zstd);
        for on in [r#"{}"#, r#"{"enabled":true}"#, r#"{"upstream_compression":null}"#, r#"{"upstream_compression":"zstd"}"#] {
            assert_eq!(parse(on), Compression::Zstd, "{on}");
        }
        for off in [r#"{"upstream_compression":"off"}"#, r#"{"upstream_compression":false}"#, r#"{"upstream_compression":"gzip"}"#, r#"{"upstream_compression":true}"#, r#"{"upstream_compression":"ZSTD"}"#, r#"{"upstream_compression":""}"#] {
            assert_eq!(parse(off), Compression::Off, "{off}");
        }
        let unrecognised = |v: &str| unrecognised_compression(Some(&serde_json::from_str(v).unwrap()));
        for quiet in [r#"{}"#, r#"{"upstream_compression":"zstd"}"#, r#"{"upstream_compression":"off"}"#, r#"{"upstream_compression":null}"#, r#"{"upstream_compression":false}"#] {
            assert_eq!(unrecognised(quiet), None, "{quiet}");
        }
        assert_eq!(unrecognised(r#"{"upstream_compression":"ZSTD"}"#).as_deref(), Some("\"ZSTD\""));
        assert_eq!(unrecognised(r#"{"upstream_compression":true}"#).as_deref(), Some("true"));

        let path = std::env::temp_dir().join(format!("rrh-compression-{}.json", std::process::id()));
        let server = Server::new(0, None, Some(path.clone()), "test".into(), None);
        assert_eq!(server.request_settings(), (false, Compression::Zstd));
        std::fs::write(&path, br#"{"enabled":true}"#).unwrap();
        assert_eq!(server.request_settings(), (true, Compression::Zstd));
        std::fs::write(&path, br#"{"enabled":true,"upstream_compression":"off"}"#).unwrap();
        assert_eq!(server.request_settings(), (true, Compression::Off));
        std::fs::write(&path, br#"{"enabled":false,"upstream_compression":"zstd"}"#).unwrap();
        assert_eq!(server.request_settings(), (false, Compression::Zstd));
        std::fs::remove_file(path).unwrap();
        // Without a settings path (tests, ad hoc runs) tagging stays on and compression follows the default.
        assert_eq!(Server::new(0, None, None, "test".into(), None).request_settings(), (true, Compression::Zstd));
    }

    #[test]
    fn only_an_unrecognised_compression_value_sets_the_warned_flag() {
        let path = std::env::temp_dir().join(format!("rrh-compression-warn-{}.json", std::process::id()));
        let server = Server::new(0, None, Some(path.clone()), "test".into(), None);
        for (settings, compression) in [
            (r#"{"enabled":true}"#, Compression::Zstd),
            (r#"{"enabled":true,"upstream_compression":null}"#, Compression::Zstd),
            (r#"{"enabled":true,"upstream_compression":"zstd"}"#, Compression::Zstd),
            (r#"{"enabled":true,"upstream_compression":"off"}"#, Compression::Off),
            (r#"{"enabled":true,"upstream_compression":false}"#, Compression::Off),
        ] {
            std::fs::write(&path, settings).unwrap();
            assert_eq!(server.request_settings().1, compression, "{settings}");
            assert!(!server.compression_value_warned.load(Ordering::Relaxed), "{settings}");
        }
        std::fs::write(&path, br#"{"enabled":true,"upstream_compression":"gzip"}"#).unwrap();
        assert_eq!(server.request_settings().1, Compression::Off);
        assert!(server.compression_value_warned.load(Ordering::Relaxed));
        // A later bad value keeps compression off too.
        std::fs::write(&path, br#"{"enabled":true,"upstream_compression":"zsdt"}"#).unwrap();
        assert_eq!(server.request_settings().1, Compression::Off);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn only_large_json_bodies_on_inference_routes_are_eligible() {
        let json = |extra: Option<(&'static str, &'static str)>| {
            let mut h = HeaderMap::new();
            h.insert("content-type", HeaderValue::from_static("application/json; charset=utf-8"));
            if let Some((k, v)) = extra {
                h.insert(k, HeaderValue::from_static(v));
            }
            h
        };
        let min = COMPRESS_MIN_BYTES;
        for path in ["/v1/messages", "/v1/messages/count_tokens", "/v1/responses", "/v1/responses/compact", "/v1/chat/completions", "/v1/decisions", "/anthropic/v1/messages"] {
            assert_eq!(eligibility(&Method::POST, path, &json(None), min), CompressionEligibility::Eligible, "{path}");
            assert_eq!(eligibility(&Method::POST, path, &json(None), min - 1), CompressionEligibility::Small, "{path}");
        }
        // Only POSTs to inference routes: not usage events, legacy completions or other body routes.
        let not_candidates = [
            (Method::PUT, "/v1/usage/events", json(None)),
            (Method::POST, "/v1/usage/events", json(None)),
            (Method::POST, "/v1/completions", json(None)),
            (Method::PUT, "/v1/messages", json(None)),
            (Method::GET, "/v1/models", json(None)),
            (Method::DELETE, "/v1/messages", json(None)),
            (Method::POST, "/v1/mcp", json(None)),
            (Method::POST, "/v1/mcp/tools", json(None)),
            (Method::POST, "/v1/messages", json(Some(("content-encoding", "gzip")))),
            (Method::POST, "/v1/messages", json(Some(("content-encoding", "identity")))),
            (Method::POST, "/v1/messages", HeaderMap::from_iter([(hyper::header::CONTENT_TYPE, HeaderValue::from_static("text/plain"))])),
            (Method::POST, "/v1/messages", HeaderMap::new()),
        ];
        for (method, path, headers) in not_candidates {
            for len in [0, min] {
                assert_eq!(eligibility(&method, path, &headers, len), CompressionEligibility::NotCandidate, "{method} {path} {headers:?}");
            }
        }
    }

    #[test]
    fn zstd_frames_round_trip_within_routers_window_limit() {
        // A spliced body (several slices plus inserted bytes) larger than Router's 8 MiB window.
        let mut raw = Vec::new();
        let mut i = 0u64;
        while raw.len() < 20 * 1024 * 1024 {
            raw.extend_from_slice(format!("{{\"role\":\"user\",\"content\":\"line {i} {}\"}},", i.wrapping_mul(0x9e37_79b9_7f4a_7c15)).as_bytes());
            i += 1;
        }
        let src = Bytes::from(raw);
        let plan: crate::json::Plan = vec![(10, 10, b"INSERTED".to_vec()), (5_000_000, 5_000_010, Vec::new())];
        let body = Chunks::spliced(&src, &plan);
        let expected: Vec<u8> = [&src[..10], b"INSERTED", &src[10..5_000_000], &src[5_000_010..]].concat();
        assert_eq!(body.len(), expected.len() as u64);

        let frame = zstd_compress(&body).unwrap();
        assert!(frame.len() < expected.len() / 2, "{} of {}", frame.len(), expected.len());
        assert_eq!(zstd::zstd_safe::get_frame_content_size(&frame).ok().flatten(), Some(expected.len() as u64));
        // Router decodes with an 8 MiB (2^23) window cap.
        let mut decoder = zstd::stream::read::Decoder::new(&frame[..]).unwrap();
        decoder.window_log_max(23).unwrap();
        let mut decoded = Vec::new();
        std::io::Read::read_to_end(&mut decoder, &mut decoded).unwrap();
        assert!(decoded == expected);
    }

    #[test]
    fn only_routers_decode_messages_mark_a_400_as_a_decode_failure() {
        let router = |m: &str| format!(r#"{{"error":{{"message":"{m}","type":"invalid_request_error","code":"invalid_request"}}}}"#);
        assert_eq!(router_decode_400(router("Request body could not be decompressed as zstd.").as_bytes()), Some(ResendUncompressedReason::Undecodable400));
        assert_eq!(router_decode_400(router("Request body must be a JSON object.").as_bytes()), Some(ResendUncompressedReason::NotJson400));
        assert_eq!(router_decode_400(router("Request body must be a single JSON object.").as_bytes()), Some(ResendUncompressedReason::NotJson400));
        for other in [
            "tool_choice.function must be a JSON object",
            "request body must be a json object.",
            "Request body contains invalid Unicode surrogate characters.",
            "messages: at least one message is required",
            "Request body could not be read.",
        ] {
            assert_eq!(router_decode_400(router(other).as_bytes()), None, "{other}");
        }
    }

    #[test]
    fn a_frame_that_fails_or_does_not_shrink_is_not_sent() {
        assert_eq!(usable_frame::<()>(Ok(Ok(vec![0; 10])), 11), Ok(vec![0; 10]));
        assert_eq!(usable_frame::<()>(Ok(Ok(vec![0; 11])), 11), Err(CompressionVerdict::NotSmaller));
        assert_eq!(usable_frame::<()>(Ok(Err(std::io::Error::other("encoder"))), 11), Err(CompressionVerdict::Error));
        assert_eq!(usable_frame(Err("panicked"), 11), Err(CompressionVerdict::Error));
    }
}
