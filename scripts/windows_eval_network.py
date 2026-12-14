from contextlib import contextmanager
import ctypes as c
import ipaddress
from uuid import UUID, uuid4


class Guid(c.Structure):
    _fields_ = [("data1", c.c_uint32), ("data2", c.c_uint16), ("data3", c.c_uint16),
                ("data4", c.c_ubyte * 8)]

    @classmethod
    def named(cls, value):
        return cls.from_buffer_copy(UUID(value).bytes_le)


class Display(c.Structure):
    _fields_ = [("name", c.c_wchar_p), ("description", c.c_wchar_p)]


class Blob(c.Structure):
    _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]


class ValueData(c.Union):
    _fields_ = [("u8", c.c_uint8), ("u16", c.c_uint16), ("u32", c.c_uint32), ("ptr", c.c_void_p)]


class Value(c.Structure):
    _fields_ = [("kind", c.c_int), ("data", ValueData)]


class Condition(c.Structure):
    _fields_ = [("key", Guid), ("match", c.c_int), ("value", Value)]


class Action(c.Structure):
    _fields_ = [("kind", c.c_uint32), ("key", Guid)]


class FilterContext(c.Union):
    _fields_ = [("raw", c.c_uint64), ("key", Guid)]


class Filter(c.Structure):
    _fields_ = [("key", Guid), ("display", Display), ("flags", c.c_uint32), ("provider", c.c_void_p),
                ("provider_data", Blob), ("layer", Guid), ("sublayer", Guid), ("weight", Value),
                ("count", c.c_uint32), ("conditions", c.POINTER(Condition)), ("action", Action),
                ("context", FilterContext), ("reserved", c.c_void_p), ("ident", c.c_uint64),
                ("effective_weight", Value)]


class Session(c.Structure):
    _fields_ = [("key", Guid), ("display", Display), ("flags", c.c_uint32), ("wait_ms", c.c_uint32),
                ("pid", c.c_uint32), ("sid", c.c_void_p), ("username", c.c_wchar_p), ("kernel", c.c_int)]


class Sublayer(c.Structure):
    _fields_ = [("key", Guid), ("display", Display), ("flags", c.c_uint32), ("provider", c.c_void_p),
                ("provider_data", Blob), ("weight", c.c_uint16)]


AUTH_CONNECT_V4 = Guid.named("c38d57d1-05a7-4c33-904f-7fbceee60e82")
AUTH_CONNECT_V6 = Guid.named("4a72393b-319f-44bc-84c3-ba54dcb3b6b4")
PACKAGE_ID = Guid.named("71bc78fa-f17c-4997-a602-6abb261f351c")
REMOTE_ADDRESS = Guid.named("b235ae9a-1d64-49b8-a44c-5ff3d9095045")
REMOTE_PORT = Guid.named("c35a604d-d22b-4e1a-91b4-68f674ee674b")
PROTOCOL = Guid.named("3971ef2b-623e-4f9a-8cb1-6e79b806b9a7")
NOT_EQUAL = 10
FWP_SID = 13
FWP_ACTION_BLOCK = 0x1001


@contextmanager
def restrict_package_network(package_sid, port):
    if not package_sid or not 1 <= port <= 65535:
        raise ValueError("a package SID and a TCP port are required")
    api = c.WinDLL("fwpuclnt.dll")
    signatures = {
        "FwpmEngineOpen0": (c.c_wchar_p, c.c_uint32, c.c_void_p, c.POINTER(Session), c.POINTER(c.c_void_p)),
        "FwpmEngineClose0": (c.c_void_p,),
        "FwpmTransactionBegin0": (c.c_void_p, c.c_uint32),
        "FwpmTransactionCommit0": (c.c_void_p,),
        "FwpmSubLayerAdd0": (c.c_void_p, c.POINTER(Sublayer), c.c_void_p),
        "FwpmFilterAdd0": (c.c_void_p, c.POINTER(Filter), c.c_void_p, c.POINTER(c.c_uint64)),
    }
    for name, arguments in signatures.items():
        function = getattr(api, name)
        function.argtypes = arguments
        function.restype = c.c_uint32

    def invoke(name, *args):
        code = getattr(api, name)(*args)
        if code == 5 and name == "FwpmTransactionBegin0":
            raise PermissionError("FwpmTransactionBegin0 returned ERROR_ACCESS_DENIED (5) for the current process. "
                                  "Start this probe from an elevated Windows terminal with WFP write permissions.")
        if code:
            raise OSError(f"{name} failed with Windows error 0x{code:08x}")

    handle = c.c_void_p()
    session = Session(display=Display("Repository evaluator network isolation"), flags=1, wait_ms=3000)
    invoke("FwpmEngineOpen0", None, 10, None, c.byref(session), c.byref(handle))
    try:
        sublayer = Sublayer(key=Guid.from_buffer_copy(uuid4().bytes_le), display=session.display, weight=0xFFFF)
        invoke("FwpmTransactionBegin0", handle, 0)
        invoke("FwpmSubLayerAdd0", handle, c.byref(sublayer), None)
        package = Condition(PACKAGE_ID, 0, Value(FWP_SID, ValueData(ptr=package_sid)))
        block_connects = (
            (AUTH_CONNECT_V4, Condition(REMOTE_ADDRESS, NOT_EQUAL,
                                        Value(3, ValueData(u32=int(ipaddress.IPv4Address("127.0.0.1")))))),
            (AUTH_CONNECT_V4, Condition(PROTOCOL, NOT_EQUAL, Value(1, ValueData(u8=6)))),
            (AUTH_CONNECT_V4, Condition(REMOTE_PORT, NOT_EQUAL, Value(2, ValueData(u16=port)))),
            (AUTH_CONNECT_V6, None),
        )
        ids = []
        for layer, blocked in block_connects:
            members = (package,) if blocked is None else (package, blocked)
            entries = (Condition * len(members))(*members)
            rule = Filter(key=Guid.from_buffer_copy(uuid4().bytes_le), display=session.display, layer=layer,
                          sublayer=sublayer.key, count=len(entries), conditions=entries,
                          action=Action(FWP_ACTION_BLOCK))
            ident = c.c_uint64()
            invoke("FwpmFilterAdd0", handle, c.byref(rule), None, c.byref(ident))
            ids.append(ident.value)
        invoke("FwpmTransactionCommit0", handle)
        yield ids
    finally:
        invoke("FwpmEngineClose0", handle)
