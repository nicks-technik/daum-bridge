"""System power routes.

Exposes the "power off" button so the Raspberry Pi can be shut down from the
dashboard without an SSH session. The privileged work lives in
:mod:`daum_bridge.power`; this module only translates its result to HTTP.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ... import power as power_control


def register(app: FastAPI, bridge) -> None:
    """Register the system power routes on ``app``."""

    @app.post("/api/system/shutdown")
    def shutdown():
        """Ask the host OS to power off immediately.

        Runs in FastAPI's threadpool (plain ``def``) because ``shutdown`` is a
        blocking subprocess call. A refused shutdown returns HTTP 500 with the
        reason in ``error`` so the UI can show it.
        """
        result = power_control.shutdown_system()
        return JSONResponse(
            result,
            status_code=200 if result.get("ok") else 500,
        )
