import logging
from typing import Optional

from desktop_env.controllers import host_recorder
from desktop_env.controllers.recording_policy import (
    recording_enabled,
    recording_unavailable_reason,
)
from desktop_env.controllers.host_recorder import HostRecorder

logger = logging.getLogger("desktopenv.pycontroller")


class PythonRecordingMixin:
    _host_recorder: Optional[HostRecorder]
    _vm_host: Optional[str]
    _vnc_port: Optional[int]
    provider_name: str
    http_server: str
    vm_ip: str

    # Record video
    def start_recording(self):
        """
        Starts recording the screen.
        """

        # OSWORLD_DEBUG_MODE no longer skips recording; RECORDING controls it.
        if not recording_enabled():
            logger.info(
                "%s; skipping start_recording()",
                recording_unavailable_reason(),
            )
            return

        if not host_recorder.supports_raw_vnc_provider(
            getattr(self, "provider_name", "")
        ):
            logger.info(
                "Provider %s does not expose a raw host-side VNC stream; skipping host recording.",
                getattr(self, "provider_name", "") or "?",
            )
            return
        if self._vnc_port is None:
            logger.warning(
                "PythonController has no vnc_port configured; skipping host recording."
            )
            return
        if self._host_recorder is not None and self._host_recorder.is_running():
            logger.info("HostRecorder already in progress; reusing.")
            return
        rec = host_recorder.get_or_create(
            self._vm_host,
            self._vnc_port,
            vm_ip=self.vm_ip,
            server_port=int(self.http_server.rsplit(":", 1)[1]),
        )
        if rec.is_running():
            logger.info("Reusing existing HostRecorder for vnc_port=%d", self._vnc_port)
            self._host_recorder = rec
            return
        if rec.start():
            logger.info("HostRecorder started: %s", rec)
            self._host_recorder = rec
        else:
            logger.warning(
                "HostRecorder failed to start for vnc_port=%d", self._vnc_port
            )

    def end_recording(self, dest: str, save: bool = True) -> bool:
        """
        Ends recording the screen. When save=False (e.g. task succeeded), stops
        recording on the VM but does not download/save the file (saves time).
        Returns True if recording was stopped (and saved when save=True), False otherwise.
        """
        # The recorder may have been started by SetupController, not this
        # controller — fetch from the shared registry keyed by (vm_host, vnc_port).
        if not host_recorder.supports_raw_vnc_provider(
            getattr(self, "provider_name", "")
        ):
            logger.debug(
                "end_recording() called for provider %s; host recorder is unsupported.",
                getattr(self, "provider_name", "") or "?",
            )
            return False
        rec = self._host_recorder
        if rec is None and self._vnc_port is not None:
            rec = host_recorder.get_or_create(
                self._vm_host,
                self._vnc_port,
                vm_ip=self.vm_ip,
                server_port=int(self.http_server.rsplit(":", 1)[1]),
            )
            if not rec.is_running():
                rec = None
        if rec is None:
            logger.debug("end_recording() called but no host recorder is active.")
            return False
        try:
            ok = rec.stop(dest, save)
        finally:
            self._host_recorder = None
        if ok:
            logger.info(
                "HostRecorder stopped successfully%s",
                " (not saved)" if not save else "",
            )
        else:
            logger.warning(
                "HostRecorder stop reported failure (dest=%s, save=%s)", dest, save
            )
        return ok
