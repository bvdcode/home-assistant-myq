"""Complete partial inventory records with camera models identified earlier."""

from dataclasses import replace

from myqcloud import MyQDevices


class CameraModels:
    """Remember the reported model of each camera across inventory refreshes."""

    def __init__(self) -> None:
        self._models: dict[str, str] = {}

    def complete(self, devices: MyQDevices) -> MyQDevices:
        """Complete partial inventory records only for previously identified cameras."""
        attached = [door.camera for door in devices.doors if door.camera is not None]
        cameras = (*devices.cameras, *attached)
        for camera in cameras:
            if camera.device_model:
                self._models[camera.serial_number] = camera.device_model

        missing = {
            camera: replace(camera, device_model=model)
            for camera in cameras
            if not camera.device_model and (model := self._models.get(camera.serial_number))
        }
        if not missing:
            return devices

        return replace(
            devices,
            cameras=tuple(missing.get(camera, camera) for camera in devices.cameras),
            doors=tuple(
                replace(door, camera=missing[door.camera])
                if door.camera is not None and door.camera in missing
                else door
                for door in devices.doors
            ),
        )
