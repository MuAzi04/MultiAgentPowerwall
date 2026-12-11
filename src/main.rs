//! Shows the backend's agent event stream live in a browser.
//!
//!     cargo run -- [ws://localhost:8765/ws]
//! then open http://localhost:3000
//!
//! Every browser tab gets its own connection to the backend and receives its
//! events unchanged (see proxy/docs/EVENTS.md): first `hello` and a catch-up of
//! the current world, then live events. All rendering happens in static/app.js.
//! Images referenced by events are fetched through /blobs/{sha256}.
//!
//! Static files (index.html, styles.css, app.js) are served from ./static,
//! so run this from the project root.

use std::sync::Arc;

use axum::{
    Router,
    extract::{
        Path, State,
        ws::{Message as WsMessage, WebSocket, WebSocketUpgrade},
    },
    http::{StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use futures_util::StreamExt;
use tokio_tungstenite::{
    connect_async_with_config,
    tungstenite::{Message, protocol::WebSocketConfig},
};
use tower_http::services::ServeDir;

#[derive(Clone)]
struct AppState {
    /// Backend event stream, e.g. ws://localhost:8765/ws
    upstream: Arc<str>,
    /// Backend HTTP base for blobs, e.g. http://localhost:8765
    http_base: Arc<str>,
    http: reqwest::Client,
}

/// ws://host:port/ws -> http://host:port
fn http_base(ws_url: &str) -> String {
    let (scheme, rest) = match ws_url.split_once("://") {
        Some(("wss", rest)) => ("https", rest),
        Some((_, rest)) => ("http", rest),
        None => ("http", ws_url),
    };
    let host = rest.split('/').next().unwrap_or(rest);
    format!("{scheme}://{host}")
}

async fn ws_handler(ws: WebSocketUpgrade, State(st): State<AppState>) -> Response {
    ws.on_upgrade(move |socket| relay(socket, st.upstream))
}

/// Pipes backend events to one browser until either side goes away.
/// The browser reconnects on close and gets a fresh catch-up.
async fn relay(mut browser: WebSocket, url: Arc<str>) {
    let config = WebSocketConfig::default().max_message_size(Some(16 * 1024 * 1024));
    let mut upstream = match connect_async_with_config(&*url, Some(config), false).await {
        Ok((ws, _resp)) => ws,
        Err(e) => {
            eprintln!("[backend unreachable at {url}: {e}]");
            let _ = browser.send(WsMessage::Close(None)).await;
            return;
        }
    };

    loop {
        tokio::select! {
            msg = upstream.next() => match msg {
                Some(Ok(Message::Text(t))) => {
                    if browser.send(WsMessage::Text(t.as_str().into())).await.is_err() {
                        break;
                    }
                }
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => break,
                Some(Ok(_)) => {} // ping/pong handled by the library
            },
            incoming = browser.recv() => match incoming {
                Some(Ok(WsMessage::Close(_))) | Some(Err(_)) | None => break,
                _ => {}
            },
        }
    }
    let _ = upstream.close(None).await;
    let _ = browser.send(WsMessage::Close(None)).await;
}

/// Images and files referenced by events live on the backend; pass them through.
async fn blob(Path(sha): Path<String>, State(st): State<AppState>) -> Response {
    if sha.len() != 64 || !sha.bytes().all(|b| b.is_ascii_hexdigit()) {
        return StatusCode::NOT_FOUND.into_response();
    }
    let resp = match st.http.get(format!("{}/blobs/{sha}", st.http_base)).send().await {
        Ok(r) if r.status().is_success() => r,
        Ok(_) => return StatusCode::NOT_FOUND.into_response(),
        Err(_) => return StatusCode::BAD_GATEWAY.into_response(),
    };
    let mime = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("application/octet-stream")
        .to_string();
    match resp.bytes().await {
        Ok(bytes) => (
            [
                (header::CONTENT_TYPE, mime),
                (header::CACHE_CONTROL, "public, max-age=31536000, immutable".to_string()),
            ],
            bytes,
        )
            .into_response(),
        Err(_) => StatusCode::BAD_GATEWAY.into_response(),
    }
}

#[tokio::main]
async fn main() {
    let url = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "ws://localhost:8765/ws".to_string());
    let state = AppState {
        http_base: http_base(&url).into(),
        upstream: url.into(),
        http: reqwest::Client::new(),
    };
    println!("backend: {}", state.upstream);

    // /ws is the live stream, /blobs/* are images; everything else
    // (/, /styles.css, /app.js) is served from the ./static directory.
    let app = Router::new()
        .route("/ws", get(ws_handler))
        .route("/blobs/{sha}", get(blob))
        .fallback_service(ServeDir::new("static"))
        .with_state(state);

    // BIND_ADDR lets Docker listen on 0.0.0.0; locally we stay on loopback.
    let bind = std::env::var("BIND_ADDR").unwrap_or_else(|_| "127.0.0.1:3000".to_string());
    let listener = tokio::net::TcpListener::bind(&bind).await.unwrap();
    println!("listening on {bind}, open http://localhost:3000");
    axum::serve(listener, app).await.unwrap();
}
