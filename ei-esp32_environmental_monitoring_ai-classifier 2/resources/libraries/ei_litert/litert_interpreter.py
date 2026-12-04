# The libraries are built from custom-ops folder (root of this repo)

import os, platform, ctypes, sys, threading
from contextlib import contextmanager

curr_dir = os.path.dirname(os.path.realpath(__file__))

system = platform.system()  # 'Linux', 'Darwin', 'Windows', etc.
machine = platform.machine().lower()  # 'x86_64', 'arm64', 'aarch64', etc.

postfix = ""
custom_op_delegate_exists = False
if machine in ("x86_64", "amd64"):
    if system == "Darwin":
        postfix = "mac_x86_64"
    elif system == "Linux":
        postfix = "linux_x86_64"
elif machine in ("arm64", "aarch64"):
    if system == "Darwin":
        postfix = "mac_arm64"
    elif system == "Linux":
        postfix = "linux_aarch64"

if postfix:
    custom_op_path = os.path.join(curr_dir, f'libei_custom_op_delegate_{postfix}.so')
    if os.path.exists(custom_op_path):
        ctypes.CDLL(custom_op_path, mode=ctypes.RTLD_GLOBAL)
        custom_op_delegate_exists = True

is_first_call = True
_xnnpack_stderr_lock = threading.Lock()

def get_litert_interpreter(model_path=None, model_content=None, num_threads=None):
    global is_first_call

    if os.environ.get('USE_LEGACY_TFLITE_INTERPRETER', '0') == '1':
        import tensorflow as tf
        interpreter = tf.lite.Interpreter(
            model_path=model_path,
            model_content=model_content,
            num_threads=num_threads,
        )
        interpreter.allocate_tensors()
        return interpreter
    else:
        from ai_edge_litert.interpreter import Interpreter
        from ai_edge_litert.interpreter import InterpreterWithCustomOps

        with suppress_xnnpack_info():
            if not custom_op_delegate_exists:
                if is_first_call:
                    if not postfix:
                        print(f'[WARN] get_litert_interpreter: postfix is empty (machine={machine}, system={system}). Custom ops are not loaded.')
                    else:
                        print(f'[WARN] resources/libraries/ei_litert/libei_custom_op_delegate_{postfix}.so is missing. Custom ops are not loaded.')
                    is_first_call = False

                interpreter = Interpreter(
                    model_path=model_path,
                    model_content=model_content,
                    num_threads=num_threads,
                )
                interpreter.allocate_tensors()
                return interpreter

            interpreter = InterpreterWithCustomOps(
                model_path=model_path,
                model_content=model_content,
                num_threads=num_threads,
                custom_op_registerers=["RegisterMyCustomOps"],
            )
            interpreter.allocate_tensors()
            return interpreter

@contextmanager
def suppress_xnnpack_info():
    if os.environ.get('DONT_SUPPRESS_XNNPACK_INFO', '0') == '1':
        yield
        return

    with _xnnpack_stderr_lock:
        FILTER_SUBSTR = "Created TensorFlow Lite XNNPACK delegate for CPU"

        # Duplicate the current stderr fd
        orig_stderr_fd = os.dup(sys.stderr.fileno())

        # Create a pipe
        r_fd, w_fd = os.pipe()

        # Replace stderr (fd 2) with write end of the pipe
        os.dup2(w_fd, sys.stderr.fileno())

        # We don't need the extra copy of w_fd
        os.close(w_fd)

        def reader():
            with os.fdopen(r_fd, "rb", closefd=True) as r, os.fdopen(orig_stderr_fd, "wb", closefd=True) as real_stderr:
                buf = b""
                while True:
                    chunk = r.read(1024)
                    if not chunk:
                        # pipe closed
                        if buf:
                            line = buf.decode(errors="replace")
                            if FILTER_SUBSTR not in line:
                                real_stderr.write(line.encode())
                                real_stderr.flush()
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line_txt = line.decode(errors="replace")
                        if FILTER_SUBSTR not in line_txt:
                            real_stderr.write(line + b"\n")
                            real_stderr.flush()

        t = threading.Thread(target=reader, daemon=True)
        t.start()

        try:
            yield
        finally:
            # Restore stderr to the original fd
            os.dup2(orig_stderr_fd, sys.stderr.fileno())
            # Closing the write end (by restoring) will make reader() exit
            t.join(timeout=1.0)
