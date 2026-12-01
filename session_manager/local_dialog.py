"""Native prompts. Values travel through anonymous pipes inside the host."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from .accounts import OperationError


class InputCancelled(Exception):
    pass


async def close_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


async def prompt(title: str, description: str, fields: list[tuple[str, str, str]]) -> dict[str, str]:
    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        str(executable), '-m', 'session_manager.local_dialog',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, **options,
    ))
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        process = await spawn
        await close_process(process)
        raise
    try:
        request = json.dumps([title, description, fields]).encode('utf-8')
        async with asyncio.timeout(300):
            output, _ = await process.communicate(request)
    except TimeoutError:
        raise OperationError('Локальное окно закрыто по тайм-ауту. Начните операцию заново.') from None
    finally:
        await close_process(process)
    if process.returncode:
        raise OperationError('Не удалось открыть окно. Проверьте, что бот запущен на компьютере с графическим рабочим столом и Tkinter.')
    values = json.loads(output.decode('utf-8'))
    if values is None:
        raise InputCancelled()
    return values


def show(title, description, fields):
    import tkinter as tk
    from tkinter import filedialog, ttk

    root = tk.Tk()
    root.title('Telegram Session Manager')
    root.minsize(520, 240)
    root.configure(background='#f3f6fa')
    root.attributes('-topmost', True)
    root.after(450, lambda: root.attributes('-topmost', False))
    style = ttk.Style(root)
    style.configure('Panel.TFrame', background='#f3f6fa')
    style.configure('Title.TLabel', background='#f3f6fa', foreground='#142439', font=('TkDefaultFont', 17, 'bold'))
    style.configure('Panel.TLabel', background='#f3f6fa', foreground='#34485f')
    panel = ttk.Frame(root, padding=26, style='Panel.TFrame')
    panel.pack(fill='both', expand=True)
    panel.columnconfigure(0, weight=1)
    ttk.Label(panel, text=title, style='Title.TLabel', wraplength=485).grid(sticky='w')
    ttk.Label(panel, text=description, style='Panel.TLabel', wraplength=485, justify='left').grid(sticky='w', pady=(8, 18))
    values = {}
    inputs = []
    for key, label, kind in fields:
        ttk.Label(panel, text=label, style='Panel.TLabel').grid(sticky='w', pady=(4, 2))
        value = values[key] = tk.StringVar()
        row = ttk.Frame(panel, style='Panel.TFrame')
        row.grid(sticky='ew', pady=(0, 8))
        entry = ttk.Entry(row, textvariable=value, show='•' if kind == 'secret' else '', width=48)
        entry.pack(side='left', fill='x', expand=True)
        inputs.append(entry)
        if kind == 'file':
            def choose(variable=value):
                path = filedialog.askopenfilename(parent=root, filetypes=[('Сессии Telethon', '*.session')])
                if path:
                    variable.set(path)
            ttk.Button(row, text='Выбрать файл', command=choose).pack(side='right', padx=(8, 0))

    result = None

    def submit(_event=None):
        nonlocal result
        for entry, value in zip(inputs, values.values()):
            if not value.get().strip():
                entry.focus_set()
                return
        result = {key: value.get() for key, value in values.items()}
        root.destroy()

    buttons = ttk.Frame(panel, style='Panel.TFrame')
    buttons.grid(sticky='e', pady=(14, 0))
    ttk.Button(buttons, text='Отмена', command=root.destroy).pack(side='left', padx=6)
    ttk.Button(buttons, text='Продолжить', command=submit).pack(side='right')
    root.bind('<Return>', submit)
    root.bind('<Escape>', lambda _event: root.destroy())
    if inputs:
        inputs[0].focus_set()
    root.mainloop()
    return result


if __name__ == '__main__':
    description = json.loads(sys.stdin.buffer.read().decode('utf-8'))
    sys.stdout.buffer.write(json.dumps(show(*description)).encode('utf-8'))
