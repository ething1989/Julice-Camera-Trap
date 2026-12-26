def reserve_current_slot(start, now, recorded, interval):
    """Prefer a longer post-restart take; only applies to unclaimed current files."""
    elapsed=(now-start).total_seconds()
    return 0 <= elapsed < interval and interval-elapsed > max(6, recorded+3)
