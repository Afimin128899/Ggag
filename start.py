"""Graphical launcher for Windows. Installs dependencies into a project venv."""

import hashlib
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

PROJECT = Path(__file__).resolve().parent
ENVIRONMENT = PROJECT / '.venv'
PYTHON = ENVIRONMENT / 'Scripts' / 'python.exe'
PYTHONW = ENVIRONMENT / 'Scripts' / 'pythonw.exe'
STAMP = ENVIRONMENT / '.requirements-sha256'
OPTIONS = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}


def install():
    root = tk.Tk()
    root.withdraw()
    if not messagebox.askokcancel('Telegram Session Manager', 'Установить зависимости в локальное окружение проекта?', parent=root):
        root.destroy()
        return False
    root.title('Установка зависимостей')
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=24)
    frame.pack()
    ttk.Label(frame, text='Устанавливаю зависимости Python…').pack(pady=(0, 12))
    progress = ttk.Progressbar(frame, mode='indeterminate', length=320)
    progress.pack()
    progress.start()
    root.protocol('WM_DELETE_WINDOW', lambda: None)
    root.deiconify()
    result = queue.Queue()

    def worker():
        options = dict(cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=300, **OPTIONS)
        try:
            executable = Path(sys.executable).with_name('python.exe')
            if not PYTHON.is_file():
                subprocess.run([str(executable), '-m', 'venv', str(ENVIRONMENT)], **options)
            subprocess.run([str(PYTHON), '-m', 'pip', 'install', '-r', 'requirements.txt'], **options)
            STAMP.write_text(requirements_digest(), encoding='ascii')
        except (OSError, subprocess.SubprocessError):
            result.put(False)
        else:
            result.put(True)

    def check():
        if result.empty():
            root.after(200, check)
        else:
            root.quit()

    threading.Thread(target=worker, daemon=True).start()
    root.after(200, check)
    root.mainloop()
    success = result.get()
    if not success:
        messagebox.showerror('Ошибка установки', 'Проверьте доступ к PyPI и запустите Start снова.', parent=root)
    root.destroy()
    return success


def requirements_digest():
    return hashlib.sha256((PROJECT / 'requirements.txt').read_bytes()).hexdigest()


def start():
    if sys.version_info < (3, 11):
        messagebox.showerror('Версия Python', 'Требуется Python 3.11 или новее.')
        return
    os.chdir(PROJECT)
    if os.name == 'nt' and Path(sys.prefix).resolve() != ENVIRONMENT.resolve():
        ready = PYTHONW.is_file() and STAMP.is_file() and STAMP.read_text(encoding='ascii') == requirements_digest()
        if ready or install():
            subprocess.Popen([str(PYTHONW), str(Path(__file__).resolve())], cwd=PROJECT, **OPTIONS)
        return
    from session_manager.__main__ import main

    main(lambda text: messagebox.showerror('Telegram Session Manager', text))


if __name__ == '__main__':
    start()
