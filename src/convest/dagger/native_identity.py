"""Read camera identity from recorded fields, without inventing identifiers."""


def camera_identity(channel):
    serial = channel.get('serial_number') or channel.get('serial')
    if (channel.get('serial_number') and channel.get('serial')
            and channel['serial_number'] != channel['serial']):
        raise ValueError('Recorded camera serial aliases disagree')
    for field in ('sensor_id', 'camera_id', 'serial_number', 'serial'):
        value = channel.get(field)
        if value:
            return dict(camera_id=value, camera_id_source=field, serial=serial)
    return dict(camera_id=None, camera_id_source=None, serial=serial)
