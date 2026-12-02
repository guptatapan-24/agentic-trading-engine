VALID_MODES = {"paper", "live"}


def normalize_trading_mode(value):
    mode = str(value or "").strip().lower()
    if mode not in VALID_MODES:
        raise ValueError("FINFLOCK_MODE must be exactly paper or live")
    return mode
