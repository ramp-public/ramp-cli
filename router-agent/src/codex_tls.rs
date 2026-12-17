use rcgen::{
    BasicConstraints, CertificateParams, CidrSubnet, DnType, ExtendedKeyUsagePurpose,
    GeneralSubtree, IsCa, Issuer, KeyPair, KeyUsagePurpose, NameConstraints,
};
use rustls_pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer};
use std::{path::Path, sync::Arc};
use time::{Duration, OffsetDateTime};
use tokio::net::TcpListener;
use tokio_rustls::TlsAcceptor;

// Only the leaf key leaves this process. Do not leave a reusable CA signing
// key on disk: other programs launched by Codex may inherit its trust bundle.
pub fn issue() -> Result<serde_json::Value, rcgen::Error> {
    let now = OffsetDateTime::now_utc();
    let expires = now + Duration::days(365);
    let mut ca = CertificateParams::default();
    ca.not_before = now - Duration::days(1);
    ca.not_after = expires;
    ca.distinguished_name
        .push(DnType::CommonName, "Ramp Router local issuer");
    ca.is_ca = IsCa::Ca(BasicConstraints::Constrained(0));
    ca.key_usages = vec![KeyUsagePurpose::KeyCertSign];
    ca.name_constraints = Some(NameConstraints {
        permitted_subtrees: vec![GeneralSubtree::IpAddress(CidrSubnet::V4(
            [127, 0, 0, 1],
            [255; 4],
        ))],
        excluded_subtrees: vec![GeneralSubtree::DnsName(String::new())],
    });
    let signer = KeyPair::generate()?;
    let root = ca.self_signed(&signer)?;
    let mut leaf = CertificateParams::new(vec!["127.0.0.1".into()])?;
    leaf.not_before = ca.not_before;
    leaf.not_after = expires;
    leaf.distinguished_name
        .push(DnType::CommonName, "Ramp Router local agent");
    leaf.extended_key_usages = vec![ExtendedKeyUsagePurpose::ServerAuth];
    let key = KeyPair::generate()?;
    let cert = leaf.signed_by(&key, &Issuer::new(ca, signer))?;
    Ok(
        serde_json::json!({"ca":root.pem(), "cert":cert.pem(), "key":key.serialize_pem(),
        "expires":expires.unix_timestamp()}),
    )
}

pub struct Gateway {
    pub socket: TcpListener,
    pub acceptor: TlsAcceptor,
    pub port: u16,
}

impl Gateway {
    pub async fn refresh(
        settings: Option<&Path>,
        current: &mut Option<Self>,
        inherited: Option<TcpListener>,
    ) {
        let Some((port, acceptor)) = settings.and_then(load) else {
            *current = None;
            return;
        };
        if let Some(active) = current {
            if active.port == port {
                active.acceptor = acceptor;
                return;
            }
        }
        let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
        let listener = match inherited {
            Some(socket) if socket.local_addr().ok() == Some(addr) => Ok(socket),
            _ => TcpListener::bind(addr).await,
        };
        if let Ok(socket) = listener {
            *current = Some(Self {
                socket,
                acceptor,
                port,
            });
        }
    }
}

fn load(settings: &Path) -> Option<(u16, TlsAcceptor)> {
    let bytes = crate::auth::read_private(&settings.with_file_name("router-codex-tls.json"))?;
    let identity: serde_json::Value = serde_json::from_slice(&bytes).ok()?;
    let port = u16::try_from(identity["port"].as_u64()?)
        .ok()
        .filter(|p| *p > 1023)?;
    let cert = CertificateDer::from_pem_slice(identity["cert"].as_str()?.as_bytes()).ok()?;
    let key = PrivateKeyDer::from_pem_slice(identity["key"].as_str()?.as_bytes()).ok()?;
    let config = rustls::ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .ok()?
    .with_no_client_auth()
    .with_single_cert(vec![cert], key)
    .ok()?;
    Some((port, TlsAcceptor::from(Arc::new(config))))
}
