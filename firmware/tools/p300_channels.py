"""Physical ADC enable mask, independent of the fixed eight wire slots."""
def active_mask(config):
    value = config.get("active_channel_mask", 255)
    if type(value) is not int or not 1 <= value <= 255:
        raise ValueError("active_channel_mask must enable at least one of CH1–CH8")
    return value


def remapped_mask(mask, mapping):
    return sum(1 << i for i, source in enumerate(mapping) if mask & (1 << (source-1)))
