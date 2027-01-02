//! Some Android OShare versions start a separate Netty file server with a
//! per-process self-signed leaf. Its identity is absent from init.connected.
//! Obtain that leaf only through the paired phone, then require the exact
//! certificate and a valid TLS signature on the normal data connection.
use super::{build_mtls_config, OShareCertVerifier, OShareInitInfo};
use crate::usb::Link;
use anyhow::{ensure, Context, Result};
use rustls::client::danger::ServerCertVerifier;
use rustls::pki_types::{ServerName, UnixTime};
use rustls::ClientConfig;
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tokio::net::TcpStream;
use tokio::time::timeout;
use tokio_rustls::TlsConnector;

fn transfer_tls(verifier: OShareCertVerifier) -> Result<Arc<ClientConfig>> {
    // The independent transfer server does not use the preview client identity.
    let provider =
        rustls::crypto::CryptoProvider::get_default().context("TLS provider not initialized")?;
    let config = ClientConfig::builder_with_provider(provider.clone())
        .with_safe_default_protocol_versions()?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(verifier))
        .with_no_client_auth();
    Ok(Arc::new(config))
}

#[cfg(test)]
pub(crate) async fn synthetic_phone(local_port: u16) -> Result<Arc<ClientConfig>> {
    from_forward(local_port).await
}

async fn from_forward(local_port: u16) -> Result<Arc<ClientConfig>> {
    super::install_tls_provider();
    let captured = Arc::new(OnceLock::new());
    let reader = transfer_tls(OShareCertVerifier::ReadCertificate(captured.clone()))?;
    let name = ServerName::try_from("localhost")?;
    let tcp = TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, local_port)).await?;
    let result = TlsConnector::from(reader).connect(name.clone(), tcp).await;
    ensure!(result.is_err(), "unexpected certificate probe handshake");
    let cert = captured
        .get()
        .context("missing paired transfer certificate")?;
    let verifier = OShareCertVerifier::PairedLeaf(cert.clone());
    // Check self-signature and validity before using the pin. A CA-issued
    // leaf continues to use the original OAF CA and client identity.
    verifier.verify_server_cert(cert, &[], &name, &[], UnixTime::now())?;
    transfer_tls(verifier)
}

pub(super) fn is_certificate_error(error: &anyhow::Error) -> bool {
    let inner = error
        .downcast_ref::<std::io::Error>()
        .and_then(std::io::Error::get_ref)
        .and_then(|e| e.downcast_ref::<rustls::Error>());
    matches!(inner, Some(rustls::Error::InvalidCertificate(_)))
}

async fn paired_configuration(link: &Link, port: u16) -> Result<Arc<ClientConfig>> {
    let local = link.forward(port).await?;
    timeout(Duration::from_secs(4), from_forward(local)).await?
}

/// For a single explicitly confirmed item the phone may have started Netty
/// without starting the preview service. There is no CA fallback here.
pub(super) async fn paired_download(
    peer: &str,
    port: u16,
    usb: Option<&Link>,
) -> Result<(u16, Arc<ClientConfig>)> {
    if let Some(link) = usb {
        ensure!(link.ip == peer, "mismatched USB peer");
        let local = if link.loopback() {
            link.forward(port).await?
        } else {
            port
        };
        return Ok((local, paired_configuration(link, port).await?));
    }
    Ok((port, paired_wireless(peer, port, None).await?))
}

async fn paired_wireless(
    peer: &str,
    port: u16,
    selected: Option<&str>,
) -> Result<Arc<ClientConfig>> {
    let link = Link::paired_wireless(selected, peer.parse()?).await?;
    let result = paired_configuration(&link, port).await;
    link.release().await;
    result
}

pub(super) async fn configuration(
    info: &OShareInitInfo,
    peer: &str,
    port: u16,
    usb: Option<&Link>,
    verify_adb: bool,
) -> Result<Arc<ClientConfig>> {
    let standard = build_mtls_config(info)?;
    let result = if let Some(link) = usb {
        paired_configuration(link, port).await
    } else {
        let serial = std::env::var("OPPO_OSHARE_ADB_SERIAL")
            .ok()
            .filter(|s| !s.is_empty());
        if (!verify_adb && serial.is_none()) || port == info.port {
            return Ok(standard);
        }
        paired_wireless(peer, port, serial.as_deref()).await
    };
    match result {
        Ok(config) => {
            tracing::info!("OShare file service certificate pinned via paired Android device");
            Ok(config)
        }
        Err(error) => {
            tracing::debug!(%error, "No independent transfer identity, using OAF CA");
            Ok(standard)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::{build_mtls_server_config, tests::test_identity, DownloadStage};
    use super::*;
    use tokio::net::TcpListener;
    use tokio_rustls::TlsAcceptor;

    fn independent_server() -> Result<TlsAcceptor> {
        let mut phone = test_identity()?;
        let dir = DownloadStage::new(&std::env::temp_dir())?;
        let out = std::process::Command::new("openssl")
            .current_dir(&dir.0)
            .args([
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-subj",
                "/CN=localhost",
                "-nodes",
                "-keyout",
                "netty.key",
                "-out",
                "netty.pem",
                "-days",
                "1",
            ])
            .output()?;
        ensure!(
            out.status.success(),
            "temporary localhost certificate failed"
        );
        phone.client_cert = std::fs::read_to_string(dir.0.join("netty.pem"))?;
        phone.client_pri_key = std::fs::read_to_string(dir.0.join("netty.key"))?;
        Ok(TlsAcceptor::from(build_mtls_server_config(&phone)?))
    }

    #[tokio::test]
    async fn independent_transfer_cert_is_bound_to_the_paired_leaf() -> Result<()> {
        let standard = build_mtls_config(&test_identity()?)?;
        let phone = independent_server()?;
        let replacement = independent_server()?;
        let socket = TcpListener::bind(("127.0.0.1", 0)).await?;
        let addr = socket.local_addr()?;
        let server = tokio::spawn(async move {
            for (acceptor, success) in [
                (&phone, false),
                (&phone, false),
                (&phone, true),
                (&replacement, false),
            ] {
                let stream = socket.accept().await.unwrap().0;
                let result = acceptor.accept(stream).await;
                assert_eq!(result.is_ok(), success);
            }
        });
        let connect = |config| async move {
            let stream = TcpStream::connect(addr).await.unwrap();
            TlsConnector::from(config)
                .connect(ServerName::try_from("localhost").unwrap(), stream)
                .await
        };
        let error = connect(standard).await.unwrap_err();
        assert!(is_certificate_error(&error.into()));
        assert!(!is_certificate_error(
            &std::io::Error::from(std::io::ErrorKind::TimedOut).into()
        ));
        let pin = from_forward(addr.port()).await?;
        assert!(connect(pin.clone()).await.is_ok());
        let error = connect(pin).await.unwrap_err();
        assert!(is_certificate_error(&error.into()));
        server.await?;
        Ok(())
    }
}
