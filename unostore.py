#!/usr/bin/env python3
"""
The `uno:` storage backend: the control plane over a workbook that is OPEN in LibreOffice Calc.

    WORKBOOK=uno:/data/cluster.ods  UNO_CONNECT='socket,host=127.0.0.1,port=2002;urp;'  python3 apiserver.py

The `.ods` backend reads and rewrites the whole file. That is fine while nobody has the
file open, and wrong the moment a person does: LibreOffice keeps its own copy of the
document in memory, never sees what the apiserver wrote to disk, and on its next save
writes its stale copy over the cluster's changes. Two writers of one file lose updates.

This backend removes the second writer. LibreOffice, started with `--accept=<UNO_CONNECT>`,
has the document open; the apiserver talks to that running document over UNO and never
touches the file. Every request reads the cells of the live document (so an edit typed
in Calc reaches the scheduler on the next heartbeat, before anyone saves), and writes back
only the cells whose value it changed itself, compared with what it read at the start of
the request. A cell the person edited in the meantime is not in that set, so it is never
overwritten; the Pods row the scheduler adds appears in Calc at once. The file on disk is
a copy that LibreOffice stores every UNO_SAVE_INTERVAL seconds while the document has
unsaved changes, so a restart begins from the last copy.

If the document is not open (the person closed it), the next request opens it again in
the running LibreOffice. If LibreOffice itself is not reachable, load() and save() raise
Unavailable, which the apiserver answers with 503.

The diff logic is pure (`diff()`, `normalize()`); the document is reached through a small
adapter (`UnoDocument`), so tests can run the same code on an in-memory document.
"""
import os, threading, time

UNO_CONNECT = os.environ.get("UNO_CONNECT", "socket,host=127.0.0.1,port=2002;urp;")
UNO_WAIT = float(os.environ.get("UNO_WAIT", "2"))   # seconds one request waits for LibreOffice
UNO_SAVE_INTERVAL = float(os.environ.get("UNO_SAVE_INTERVAL", "15"))


from storage import Unavailable   # LibreOffice is not reachable (yet): answered with 503


def file_path(workbook):
    return os.path.abspath(workbook[len("uno:"):])


# ------------------------------------------------------------------ pure part

def normalize(v):
    """One cell value as both sides compare it. Calc returns every number as a float and
    an empty cell as ''; openpyxl rows carry ints, bools and None."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def matrix(rows):
    return [[normalize(v) for v in row] for row in rows]


def diff(old, new):
    """Cells to write so that a sheet that held `old` holds `new`: [(row, col, value)].
    A cell the writer did not change is left out, whatever the sheet holds now."""
    out = []
    for r in range(max(len(old), len(new))):
        o = old[r] if r < len(old) else []
        n = new[r] if r < len(new) else []
        for c in range(max(len(o), len(n))):
            ov = o[c] if c < len(o) else ""
            nv = n[c] if c < len(n) else ""
            if ov != nv:
                out.append((r, c, nv))
    return out


def trim(rows):
    """Drop the empty tail of each row and the empty rows at the end."""
    out = []
    for row in rows:
        row = list(row)
        while row and row[-1] == "":
            row.pop()
        out.append(row)
    while out and not out[-1]:
        out.pop()
    return out


# ------------------------------------------------------------------ the live document

class UnoDocument:
    """A spreadsheet document open in a running LibreOffice, reached over UNO."""

    def __init__(self, doc):
        self.doc = doc

    def names(self):
        return list(self.doc.Sheets.ElementNames)

    def read(self, name):
        sh = self.doc.Sheets.getByName(name)
        cur = sh.createCursor()
        cur.gotoEndOfUsedArea(False)
        a = cur.RangeAddress
        data = sh.getCellRangeByPosition(0, 0, a.EndColumn, a.EndRow).DataArray
        return trim(matrix(data))

    def add(self, name):
        self.doc.Sheets.insertNewByName(name, self.doc.Sheets.Count)

    def write(self, name, cells):
        sh = self.doc.Sheets.getByName(name)
        for r, c, v in cells:
            cell = sh.getCellByPosition(c, r)
            if v == "":
                cell.setString("")
            elif isinstance(v, (int, float)):
                cell.setValue(v)
            else:
                cell.setString(str(v))

    def lock(self):
        # No undo step for what the apiserver writes: Ctrl+Z in Calc takes back what the
        # person typed, not the scheduler's last heartbeat. (Not IsUndoEnabled=False:
        # that sets the undo depth to 0 and drops the person's history. Not
        # lockControllers() either: with it, Calc recorded the cells in spite of the lock.)
        self.doc.UndoManager.lock()

    def unlock(self):
        self.doc.UndoManager.unlock()

    def modified(self):
        return self.doc.isModified()

    def store(self):
        self.doc.store()


class Live:
    """The connection to LibreOffice and the document for one workbook path."""

    def __init__(self, path, connect=UNO_CONNECT):
        self.path, self.connect = path, connect
        self.desktop = None
        self.lock = threading.RLock()
        self.saver = None

    def _desktop(self):
        import uno
        local = uno.getComponentContext()
        resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
        deadline = time.time() + UNO_WAIT
        while True:
            try:
                ctx = resolver.resolve(f"uno:{self.connect}StarOffice.ComponentContext")
                return ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            except Exception as e:   # NoConnectException until soffice listens
                if time.time() >= deadline:
                    raise Unavailable(f"LibreOffice does not answer on {self.connect}: {e}")
                time.sleep(1)

    def _find(self):
        import uno
        url = uno.systemPathToFileUrl(self.path)
        comps = self.desktop.Components.createEnumeration()
        while comps.hasMoreElements():
            c = comps.nextElement()
            if hasattr(c, "getURL") and c.getURL() == url and hasattr(c, "Sheets"):
                return c
        if not os.path.exists(self.path):
            return None
        # Closed by the person, or not opened yet: open it again where they will see it.
        return self.desktop.loadComponentFromURL(url, "_default", 0, ())

    def document(self):
        """The open document, or None if the file does not exist yet."""
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.desktop is None:
                        self.desktop = self._desktop()
                    doc = self._find()
                    if self.saver is None and UNO_SAVE_INTERVAL > 0:
                        self.saver = threading.Thread(target=self._autosave, daemon=True)
                        self.saver.start()
                    return UnoDocument(doc) if doc is not None else None
                except Unavailable:
                    raise
                except Exception as e:   # DisposedException: LibreOffice restarted
                    self.desktop = None
                    if attempt == 2:
                        raise Unavailable(f"lost LibreOffice: {e}")

    def _autosave(self):
        while True:
            time.sleep(UNO_SAVE_INTERVAL)
            try:
                with self.lock:
                    d = self.document()
                    if d is not None and d.modified():
                        d.store()
            except Exception as e:
                print(f"[unostore] autosave: {e}", flush=True)


# ------------------------------------------------------------------ storage API

_LIVE = {}


def _live(workbook):
    path = file_path(workbook)
    return _LIVE.setdefault(path, Live(path))


def load_from(doc):
    """Workbook + snapshot from an adapter (UnoDocument or a test double)."""
    import openpyxl
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    snap = {}
    for name in doc.names():
        rows = doc.read(name)
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(list(row))
        snap[name] = rows
    wb._sk_snapshot = snap
    return wb


def save_to(doc, wb):
    """Write into the document only the cells this workbook changed since it was read."""
    snap = getattr(wb, "_sk_snapshot", None)
    have = set(doc.names())
    plan = []
    for name in wb.sheetnames:
        new = trim(matrix(wb[name].iter_rows(values_only=True)))
        if name not in have:
            doc.add(name); old = []
        elif snap is not None and name in snap:
            old = snap[name]
        else:
            old = doc.read(name)     # a workbook that was never read: compare with what is there
        cells = diff(old, new)
        if cells:
            plan.append((name, cells))
        if snap is not None:
            snap[name] = new
    if not plan:
        return 0
    doc.lock()
    try:
        for name, cells in plan:
            doc.write(name, cells)
    finally:
        doc.unlock()
    return sum(len(c) for _, c in plan)


def load(workbook):
    live = _live(workbook)
    with live.lock:
        doc = live.document()
        return None if doc is None else load_from(doc)


def save(wb, workbook):
    live = _live(workbook)
    with live.lock:
        doc = live.document()
        if doc is None:
            # The very first save: there is no document to open yet. Write the file the
            # ordinary way, then open it in LibreOffice, where every later write goes.
            import storage
            storage._save_ods(wb, live.path)
            doc = live.document()
            wb._sk_snapshot = {n: trim(matrix(wb[n].iter_rows(values_only=True))) for n in wb.sheetnames}
            return
        save_to(doc, wb)
