"""Opt-in exact CK3 1.20.1.2 letter event window consumer; no engine access."""
import hashlib
import runtime_native_event as native
import runtime_generic_event_material as generic

WINDOW = 'gui/event_windows/letter_event.gui'
ORIGINAL_SHA256 = 'eb141a50868cd0f32cb9327630a895024edaa9e7580ab4520be88032bfc4ee8c'
_ROOT = 'datacontext = "[EventWindow.AccessEventWindowData]"'
_ROW = 'button_event_letter = {'


def _seams(option_count, manifest_sha256):
    tag = generic.native_option_tag(option_count)
    header = native._states(True, suffix=generic.suffix(
        header=True, tag=tag, manifest_sha256=manifest_sha256, letter_window=True))
    row = native._states(False, suffix=generic.suffix(
        header=False, tag=tag, manifest_sha256=manifest_sha256, letter_window=True))
    row += '\n' + generic.select_states(tag)
    return ((_ROOT, _ROOT + '\n' + header),
            (_ROW, _ROW + '\n' + row))


def render_window(original, *, option_count, manifest_sha256):
    if hashlib.sha256(original).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('original letter event window version differs')
    text = original.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in text else '\n'
    for old, new in _seams(option_count, manifest_sha256):
        if text.count(old) != 1:
            raise ValueError('letter window native root/row anchor differs')
        text = text.replace(old, new.replace('\n', nl), 1)
    return text.encode('utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8')


def restore_window(compiled, *, option_count, manifest_sha256):
    text = compiled.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in text else '\n'
    for old, new in _seams(option_count, manifest_sha256):
        new = new.replace('\n', nl)
        if text.count(new) != 1:
            raise ValueError('compiled letter window native root/row seam differs')
        text = text.replace(new, old, 1)
    restored = text.encode('utf-8-sig' if compiled.startswith(b'\xef\xbb\xbf') else 'utf-8')
    if hashlib.sha256(restored).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('restored letter window original identity differs')
    return restored
