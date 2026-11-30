"""Opt-in exact CK3 1.20.1.2 big event window consumer; no engine access."""
import hashlib
import runtime_native_event as native
import runtime_generic_event_material as generic

WINDOW = 'gui/event_windows/big_event_window.gui'
ORIGINAL_SHA256 = '37865db6003821128b0e04fd1df6f689d73f49d3bd915e8bedb07040971550a5'
_ROOT = 'datacontext = "[EventWindow.AccessEventWindowData]"'
_ROW = 'button_eventoption = {}'


def _seams(option_count, manifest_sha256):
    tag = generic.native_option_tag(option_count)
    header = native._states(True, suffix=generic.suffix(
        header=True, tag=tag, manifest_sha256=manifest_sha256, big_window=True))
    row = native._states(False, suffix=generic.suffix(
        header=False, tag=tag, manifest_sha256=manifest_sha256, big_window=True))
    row += '\n' + generic.select_states(tag)
    return ((_ROOT, _ROOT + '\n' + header),
            (_ROW, 'button_eventoption = {\n' + row + '\n}'))


def render_window(original, *, option_count, manifest_sha256):
    if hashlib.sha256(original).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('original big event window version differs')
    text = original.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in text else '\n'
    for old, new in _seams(option_count, manifest_sha256):
        if text.count(old) != 1:
            raise ValueError('big window native root/row anchor differs')
        text = text.replace(old, new.replace('\n', nl), 1)
    return text.encode('utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8')


def restore_window(compiled, *, option_count, manifest_sha256):
    text = compiled.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in text else '\n'
    for old, new in _seams(option_count, manifest_sha256):
        new = new.replace('\n', nl)
        if text.count(new) != 1:
            raise ValueError('compiled big window native root/row seam differs')
        text = text.replace(new, old, 1)
    restored = text.encode('utf-8-sig' if compiled.startswith(b'\xef\xbb\xbf') else 'utf-8')
    if hashlib.sha256(restored).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('restored big window original identity differs')
    return restored
