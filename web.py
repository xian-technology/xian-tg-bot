from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.responses import FileResponse

# Plugin endpoints (e.g. /address/{telegram_id}) answer without authentication,
# so the server listens on loopback unless `webserver_host` says otherwise.
DEFAULT_WEB_HOST = "127.0.0.1"


class WebAppWrapper:
    def __init__(self, res_path: Path, host: str = DEFAULT_WEB_HOST, port: int = 5000):
        self.res_path = res_path
        self.host = host
        self.port = port
        self.srv = None
        self.app = FastAPI(title="TGBF2")

        @self.app.exception_handler(404)
        async def ex(req, exc):
            return FileResponse(self.res_path / "404.html", status_code=404)

        @self.app.get("/", include_in_schema=False)
        async def root():
            return FileResponse(self.res_path / "root.html")

    def run(self) -> uvicorn.Server:
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host=self.host, port=self.port, log_config=None)
        )

        return self.srv

    def add_endpoint(self, path, endpoint):
        self.app.add_api_route(path, endpoint)

    def remove_endpoint(self, path):
        self.app.routes[:] = [
            route
            for route in self.app.routes
            if not (isinstance(route, APIRoute) and route.path == path)
        ]
        self.app.openapi_schema = None

    async def stop(self):
        if self.srv and self.srv.started:
            self.srv.should_exit = True
            await self.srv.shutdown()
