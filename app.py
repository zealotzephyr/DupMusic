"""DupMusic: หน้าจอหาและลบไฟล์เพลงซ้ำ"""
import ctypes
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import engine

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache.db")
ON, OFF = "☑", "☐"
REASON = {engine.EXACT: "ไฟล์เหมือนกันทุกไบต์", engine.AUDIO: "เสียงเดียวกัน", engine.NAME: "ชื่อและความยาวตรงกัน"}


def fmt_size(n):
    return f"{n / 1024 ** 3:.2f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.1f} MB"


def fmt_time(s):
    return f"{int(s) // 60}:{int(s) % 60:02d}"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("DupMusic - หาไฟล์เพลงซ้ำ")
        k = self.winfo_fpixels("1i") / 96
        self.geometry(f"{int(1120 * k)}x{int(680 * k)}")
        self.minsize(int(860 * k), int(460 * k))
        self.option_add("*Font", ("Leelawadee UI", 10))
        style = ttk.Style(self)
        style.configure(".", font=("Leelawadee UI", 10))
        style.configure("Treeview", rowheight=int(27 * k))
        style.configure("Treeview.Heading", font=("Leelawadee UI", 10), padding=(4, 4))
        style.configure("Big.TButton", padding=(14, 6))

        self.folders, self.groups = [], []
        self.marked, self.rows, self.group_rows = set(), {}, {}
        self.events, self.stop, self.busy = queue.Queue(), threading.Event(), False

        top = ttk.Frame(self, padding=(12, 12, 12, 6))
        top.pack(fill="x")
        self.folder_list = tk.Listbox(top, height=3, activestyle="none", relief="solid", borderwidth=1)
        self.folder_list.pack(side="left", fill="x", expand=True)
        side = ttk.Frame(top)
        side.pack(side="left", padx=(8, 0), anchor="n")
        self.b_add = ttk.Button(side, text="เพิ่มโฟลเดอร์…", command=self.add_folder)
        self.b_add.pack(fill="x")
        self.b_del = ttk.Button(side, text="เอาออก", command=self.remove_folder)
        self.b_del.pack(fill="x", pady=(4, 0))

        opts = ttk.Frame(self, padding=(12, 0, 12, 6))
        opts.pack(fill="x")
        self.mode = tk.StringVar(value="audio")
        self.r_audio = ttk.Radiobutton(opts, text="เทียบเสียงจริง (แม่นกว่า)", variable=self.mode, value="audio")
        self.r_name = ttk.Radiobutton(opts, text="เทียบชื่อและความยาว (เร็วกว่า)", variable=self.mode, value="name")
        self.r_audio.pack(side="left")
        self.r_name.pack(side="left", padx=12)
        self.b_scan = ttk.Button(opts, text="เริ่มสแกน", style="Big.TButton", command=self.scan_or_stop)
        self.b_scan.pack(side="right")

        # แถบล่างต้อง pack ก่อนตาราง เพื่อไม่ให้หายเมื่อหน้าต่างเตี้ย
        bottom = ttk.Frame(self, padding=(12, 6, 12, 12))
        bottom.pack(side="bottom", fill="x")
        self.b_delete = ttk.Button(bottom, text="ลบไฟล์ที่เลือก", style="Big.TButton", command=self.delete)
        self.b_delete.pack(side="right")
        self.b_auto = ttk.Button(bottom, text="เลือกบิตเรตต่ำกว่าทุกกลุ่ม", command=self.mark_all)
        self.b_auto.pack(side="left")
        self.b_none = ttk.Button(bottom, text="ไม่เลือกเลย", command=self.mark_none)
        self.b_none.pack(side="left", padx=6)
        self.b_bad = ttk.Button(bottom, text="", command=self.show_unreadable)
        self.summary = ttk.Label(bottom, text="")
        self.summary.pack(side="right", padx=12)

        stat = ttk.Frame(self, padding=(12, 0))
        stat.pack(side="bottom", fill="x")
        self.status = ttk.Label(stat, text="เพิ่มโฟลเดอร์เพลง แล้วกดเริ่มสแกน")
        self.status.pack(side="left")
        self.bar = ttk.Progressbar(stat, length=int(260 * k))

        mid = ttk.Frame(self, padding=(12, 0, 12, 6))
        mid.pack(fill="both", expand=True)
        cols = (("kbps", "บิตเรต", 95, "e"), ("codec", "ชนิด", 70, "w"), ("time", "ความยาว", 85, "e"),
                ("size", "ขนาด", 85, "e"), ("why", "ซ้ำเพราะ", 150, "w"), ("folder", "โฟลเดอร์", 280, "w"))
        self.tree = ttk.Treeview(mid, columns=[c[0] for c in cols], selectmode="browse")
        self.tree.heading("#0", text="ไฟล์ (ติ๊ก = จะลบ)", anchor="w")
        self.tree.column("#0", width=int(340 * k), minwidth=int(200 * k))
        for cid, text, w, anchor in cols:
            self.tree.heading(cid, text=text, anchor=anchor)
            self.tree.column(cid, width=int(w * k), anchor=anchor, stretch=cid == "folder")
        sb = ttk.Scrollbar(mid, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.tag_configure("group", background="#e9edf2")
        self.tree.tag_configure("keep", foreground="#1b6e3c")
        self.tree.tag_configure("drop", foreground="#b3261e")
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<Double-1>", self.on_double)
        self.tree.bind("<space>", self.on_space)
        self.tree.bind("<Button-3>", self.on_menu)

        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label="เล่นเพลง", command=lambda: self.play(self.menu_track))
        self.menu.add_command(label="เปิดโฟลเดอร์ที่อยู่", command=lambda: self.reveal(self.menu_track))
        self.menu.add_separator()
        self.menu.add_command(label="เก็บเฉพาะไฟล์นี้", command=lambda: self.keep_only(self.menu_track))

        self.unreadable = []
        self.refresh()
        self.after(80, self.pump)

    # ----- โฟลเดอร์ -----
    def add_folder(self, path=None):
        path = path or filedialog.askdirectory(title="เลือกโฟลเดอร์เพลง", mustexist=True)
        if path:
            path = os.path.normpath(path)
            if path not in self.folders:
                self.folders.append(path)
                self.folder_list.insert("end", path)
            self.refresh()

    def remove_folder(self):
        sel = self.folder_list.curselection()
        if sel:
            self.folder_list.delete(sel[0])
            del self.folders[sel[0]]
            self.refresh()

    # ----- งานเบื้องหลัง -----
    def run(self, job, on_done):
        self.busy = True
        self.stop.clear()
        self.bar.pack(side="right")
        self.refresh()
        last = [0.0]

        def progress(text, n, total):
            now = time.monotonic()
            if now - last[0] > 0.05 or n == total:
                last[0] = now
                self.events.put(("progress", text, n, total))

        def body():
            try:
                self.events.put(("done", on_done, job(progress)))
            except engine.Cancelled:
                self.events.put(("cancelled",))
            except Exception as e:
                self.events.put(("error", str(e)))
        threading.Thread(target=body, daemon=True).start()

    def pump(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if ev[0] == "progress":
                    _, text, n, total = ev
                    self.status["text"] = f"{text} {n:,}/{total:,}" if total else text + "…"
                    self.bar["maximum"], self.bar["value"] = max(1, total), n
                    continue
                self.busy = False
                self.bar.pack_forget()
                if ev[0] == "done":
                    ev[1](ev[2])
                elif ev[0] == "cancelled":
                    self.status["text"] = "หยุดสแกนแล้ว"
                else:
                    self.status["text"] = "เกิดข้อผิดพลาด"
                    messagebox.showerror("DupMusic", ev[1], parent=self)
                self.refresh()
        except queue.Empty:
            pass
        self.after(80, self.pump)

    def scan_or_stop(self):
        if self.busy:
            self.stop.set()
            self.status["text"] = "กำลังหยุด…"
            return
        self.groups, self.marked, self.unreadable = [], set(), []
        self.fill()
        folders, audio = list(self.folders), self.mode.get() == "audio"
        self.run(lambda p: engine.scan(folders, audio, p, self.stop.is_set, CACHE), self.scanned)

    def scanned(self, res):
        self.groups, self.unreadable = res.groups, res.unreadable
        extra = sum(len(g) - 1 for g in self.groups)
        text = f"ตรวจ {res.total:,} ไฟล์ พบซ้ำ {len(self.groups):,} กลุ่ม ({extra:,} ไฟล์เกิน)"
        if res.online_only:
            text += f" ข้ามไฟล์ที่อยู่บนคลาวด์ {res.online_only:,} ไฟล์"
        self.status["text"] = text
        # ที่ตรงกันแค่ชื่ออาจเป็นคนละเวอร์ชัน จึงไม่ติ๊กให้เอง
        self.marked = {t for g in self.groups for t in g[1:] if t.reason != engine.NAME}
        self.fill()

    # ----- ตาราง -----
    def fill(self):
        self.tree.delete(*self.tree.get_children())
        self.rows, self.group_rows = {}, {}
        for g in self.groups:
            best = g[0]
            name = f"{best.artist} - {best.title}" if best.artist and best.title else \
                os.path.splitext(os.path.basename(best.path))[0]
            head = self.tree.insert("", "end", text=f"{name}  ({len(g)} ไฟล์)", open=True, tags=("group",))
            for t in g:
                row = self.tree.insert(head, "end", values=(
                    f"{t.kbps:,} kbps", t.codec.split("_")[0].upper(), fmt_time(t.duration), fmt_size(t.size),
                    REASON.get(t.reason, "คุณภาพดีที่สุด"), os.path.dirname(t.path)))
                self.rows[row], self.group_rows[t] = t, (row, g)
                self.paint(t)
        self.refresh()

    def paint(self, t):
        on = t in self.marked
        self.tree.item(self.group_rows[t][0], text=f"{ON if on else OFF}  {os.path.basename(t.path)}",
                       tags=("drop" if on else "keep",))

    def toggle(self, t):
        if self.busy:
            return
        g = self.group_rows[t][1]
        if t in self.marked:
            self.marked.remove(t)
        elif all(x in self.marked for x in g if x is not t):
            self.bell()
            self.status["text"] = "ต้องเหลืออย่างน้อย 1 ไฟล์ในกลุ่ม เอาติ๊กไฟล์อื่นออกก่อน"
            return
        else:
            self.marked.add(t)
        self.paint(t)
        self.refresh()

    def keep_only(self, t):
        if self.busy:
            return
        g = self.group_rows[t][1]
        self.marked |= set(g)
        self.marked.remove(t)
        for x in g:
            self.paint(x)
        self.refresh()

    def mark_all(self):
        self.marked = {t for g in self.groups for t in g[1:]}
        for t in self.group_rows:
            self.paint(t)
        self.refresh()

    def mark_none(self):
        self.marked = set()
        for t in self.group_rows:
            self.paint(t)
        self.refresh()

    def on_click(self, e):
        t = self.rows.get(self.tree.identify_row(e.y))
        if t and self.tree.identify_column(e.x) == "#0":
            self.toggle(t)

    def on_double(self, e):
        t = self.rows.get(self.tree.identify_row(e.y))
        if t and self.tree.identify_column(e.x) != "#0":
            self.play(t)

    def on_space(self, _):
        t = self.rows.get(self.tree.focus())
        if t:
            self.toggle(t)
        return "break"

    def on_menu(self, e):
        row = self.tree.identify_row(e.y)
        if row in self.rows:
            self.tree.selection_set(row)
            self.menu_track = self.rows[row]
            self.menu.tk_popup(e.x_root, e.y_root)

    def play(self, t):
        try:
            os.startfile(t.path)
        except OSError as e:
            messagebox.showerror("DupMusic", str(e), parent=self)

    def reveal(self, t):
        subprocess.Popen(f'explorer /select,"{t.path}"')

    def show_unreadable(self):
        lines = [f"{p}\n    {why}" for p, why in self.unreadable]
        self.show_list("ไฟล์ที่อ่านไม่ได้ (ไม่ถูกแตะต้อง)", lines)

    def show_list(self, title, lines):
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("760x380")
        box = tk.Text(win, wrap="word", padx=10, pady=10)
        box.pack(fill="both", expand=True)
        box.insert("1.0", "\n".join(lines))
        box["state"] = "disabled"

    def refresh(self):
        def state(w, ok):
            w.state(["!disabled" if ok else "disabled"])
        idle = not self.busy
        for w in (self.b_add, self.r_audio, self.r_name):
            state(w, idle)
        state(self.b_del, idle and self.folders)
        state(self.b_scan, self.busy or self.folders)
        self.b_scan["text"] = "หยุด" if self.busy else "เริ่มสแกน"
        for w in (self.b_auto, self.b_none):
            state(w, idle and self.groups)
        state(self.b_delete, idle and self.marked)
        size = sum(t.size for t in self.marked)
        self.summary["text"] = f"เลือก {len(self.marked):,} ไฟล์ ได้พื้นที่คืน {fmt_size(size)}" if self.groups else ""
        if self.unreadable:
            self.b_bad["text"] = f"อ่านไม่ได้ {len(self.unreadable):,} ไฟล์"
            self.b_bad.pack(side="left")
        else:
            self.b_bad.pack_forget()

    # ----- ลบ -----
    def delete(self):
        size = sum(t.size for t in self.marked)
        if not messagebox.askokcancel(
                "ลบไฟล์ที่เลือก", f"ย้าย {len(self.marked):,} ไฟล์ ({fmt_size(size)}) ลงถังรีไซเคิล?\n\n"
                "กู้คืนได้จากถังรีไซเคิล", icon="warning", default="cancel", parent=self):
            return
        groups, marked = self.groups, set(self.marked)
        self.run(lambda p: engine.delete_marked(groups, marked, p), self.deleted)
        self.b_scan.state(["disabled"])     # การลบหยุดกลางคันไม่ได้

    def deleted(self, res):
        done, failed = res
        gone = set(done)
        self.marked -= gone
        self.groups = [g for g in ([t for t in g if t not in gone] for g in self.groups) if len(g) > 1]
        self.marked &= {t for g in self.groups for t in g}
        self.fill()
        text = f"ย้ายลงถังรีไซเคิลแล้ว {len(done):,} ไฟล์ ({fmt_size(sum(t.size for t in done))})"
        self.status["text"] = text + (f" ลบไม่ได้ {len(failed):,} ไฟล์" if failed else "")
        if failed:
            self.show_list("ไฟล์ที่ลบไม่ได้", [f"{p}\n    {why}" for p, why in failed])


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except OSError:
        pass
    App().mainloop()
