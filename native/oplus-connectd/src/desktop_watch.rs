use crate::notifications;
use std::time::Duration;
use tokio::sync::watch;
use zbus::Connection;

// Only a live, unlocked desktop may view or act on an invitation. Monitor
// independently so a slow session bus cannot stall the encrypted socket.
pub fn desktop() -> watch::Receiver<Option<Connection>> {
    let (tx, rx) = watch::channel(None);
    tokio::spawn(async move {
        let Ok(Ok(bus)) = tokio::time::timeout(Duration::from_secs(1), Connection::session()).await
        else {
            return;
        };
        monitor(tx, bus).await;
    });
    rx
}

pub(crate) async fn monitor(tx: watch::Sender<Option<Connection>>, bus: Connection) {
    let mut first = true;
    while !tx.is_closed() && notifications::unlocked(Some(&bus)).await {
        if first {
            if tx.send(Some(bus.clone())).is_err() {
                break;
            }
            first = false;
        }
        tokio::select! {
            _ = tx.closed() => break,
            _ = tokio::time::sleep(Duration::from_millis(750)) => {}
        }
    }
}
