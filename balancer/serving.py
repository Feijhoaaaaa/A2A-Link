"""The HTTP server of the balancer, which the dashboard can stop."""
import uvicorn


def local_server(app, **options) -> uvicorn.Server:
    # Open dashboards hold an endless event stream, so waiting for clients needs a limit.
    server = uvicorn.Server(uvicorn.Config(app, timeout_graceful_shutdown=3, **options))
    app.state.server = server
    return server
