"""Local password storage and scoped SSH sessions for training workers."""

from contextlib import ExitStack
from dataclasses import replace
import os
from pathlib import Path
from threading import Lock

from ..storage import EvalError, json_digest, write_text
from .remote_docker import parse_remote_host
from .ssh_password import password_session


def password_path(ssh, reference):
    root = Path(os.environ.get("CAP_EVAL_SECRETS_DIR") or Path.home() / ".cap-eval" / "secrets")
    return root / "ssh-workers" / json_digest([ssh, reference])


def save_worker_password(ssh, reference, password):
    if not isinstance(password, str) or not 0 < len(password) <= 1024 or "\0" in password:
        raise EvalError("请输入有效的 SSH 密码。")
    path = password_path(ssh, reference)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    write_text(path, password)
    return path


class SavedWorkerSSH:
    def __init__(self, node):
        self.address = node["ssh"]
        self.path = password_path(self.address, node["ssh_credential_ref"])
        self.host = parse_remote_host(self.address, user_config=True)
        self.lock = Lock()
        self.stack = ExitStack()
        self.session = None

    def __enter__(self):
        return replace(self.host, transport=self)

    def __exit__(self, *_args):
        with self.lock:
            self.stack.close()

    def current(self):
        with self.lock:
            client = self.session.client.get_transport() if self.session is not None else None
            if client is None or not client.is_active():
                self.stack.close()
                try:
                    with self.path.open(encoding="utf-8", newline="") as stream:
                        password = stream.read(1025)
                except (OSError, UnicodeError):
                    raise EvalError(f"请在管理 Profile 中为 {self.address} 保存 SSH 密码。") from None
                if not 0 < len(password) <= 1024:
                    raise EvalError(f"请在管理 Profile 中为 {self.address} 保存 SSH 密码。")
                try:
                    self.session = self.stack.enter_context(password_session(self.host, saved_password=password))
                finally:
                    del password
            return self.session

    def run(self, *args, **kwargs):
        return self.current().run(*args, **kwargs)

    def spawn(self, *args, **kwargs):
        return self.current().spawn(*args, **kwargs)
