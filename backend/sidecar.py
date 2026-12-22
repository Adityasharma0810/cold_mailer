"""Desktop-only sidecar. The parent owns stdin and receives readiness after bind."""
import multiprocessing
import os
import sys
import threading

def run():
    from coldpilot.config import get_paths
    get_paths()
    if "--check-voice" in sys.argv:
        from faster_whisper import WhisperModel
        from kokoro_onnx import Kokoro
        import onnx_asr
        print("Voice imports OK")
        return
    # Load native CPU libraries before the stdin watchdog and worker threads.
    # On Windows, a blocking read can stall initialization of the native CRT.
    import numpy
    import onnxruntime
    from faster_whisper import WhisperModel
    from kokoro_onnx import Kokoro
    import uvicorn
    from coldpilot.main import app
    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            print("COLDPILOT_READY", flush=True)
    # Never compete with the user's running mailbox during the desktop smoke test.
    port = 17857 if os.environ.get("COLDPILOT_SMOKE") == "1" and os.environ.get("COLDPILOT_DEMO") == "1" else 17850
    server = Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_level="warning"))
    def monitor():
        if os.name == "nt":
            import ctypes
            import msvcrt
            import time
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
            available = ctypes.c_ulong()
            # EOF means the shell closed. Any byte on this dedicated pipe is quit.
            while ctypes.windll.kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
                if available.value:
                    break
                time.sleep(0.25)
        else:
            sys.stdin.readline()
        server.should_exit = True
    threading.Thread(target=monitor, daemon=True).start()
    server.run()

if __name__ == "__main__":
    multiprocessing.freeze_support()
    run()

