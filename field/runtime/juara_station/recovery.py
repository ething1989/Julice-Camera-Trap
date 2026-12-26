from datetime import timedelta


def reserve_current_slot(start, now, recorded, interval):
    """Prefer a longer post-restart take; only applies to unclaimed current files."""
    elapsed=(now-start).total_seconds()
    return 0 <= elapsed < interval and interval-elapsed > max(6, recorded+3)


def align_stream(audio, expected, now, seconds, occupied):
    """Anchor the next unread sample, never change an open file or rewind into a completed one."""
    if audio.process is None:
        return None
    actual = now - timedelta(seconds=audio.chunks.qsize()/8)
    offset = actual.timestamp() % seconds
    slot = actual - timedelta(seconds=offset)
    if slot < expected or seconds-offset < 3 or (slot == expected and offset < 9):
        return None
    if occupied(slot):
        return None
    audio.started = actual - timedelta(seconds=audio.consumed/48000)
    return actual
