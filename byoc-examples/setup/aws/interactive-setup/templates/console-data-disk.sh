SETUP_VOLUME_ID=${1:?Pass DataVolumeId from prepare-console-ec2.sh}
SETUP_SERIAL=${SETUP_VOLUME_ID//-/}
mapfile -t SETUP_DEVICES < <(lsblk -dnpo PATH,SERIAL | awk -v serial="$SETUP_SERIAL" '$2 == serial {print $1}')
[ "${#SETUP_DEVICES[@]}" -eq 1 ] || { echo 'Cannot identify the Console data volume by its EBS volume ID. Check the DataVolumeId in console-launch.json and confirm that the volume is attached to this EC2 instance. The disk was not changed.' >&2; exit 1; }
SETUP_DEVICE=${SETUP_DEVICES[0]}
[ "$(lsblk -nro TYPE "$SETUP_DEVICE" | wc -l)" -eq 1 ] || { echo 'The selected Console data volume has partitions. Disk preparation stopped. Ask the EC2 operator to confirm the original Console data volume before continuing.' >&2; exit 1; }
SETUP_BLKID_STATUS=0
SETUP_FSTYPE=$(sudo blkid -p -s TYPE -o value "$SETUP_DEVICE") || SETUP_BLKID_STATUS=$?
[ "$SETUP_BLKID_STATUS" -eq 0 ] || [ "$SETUP_BLKID_STATUS" -eq 2 ] || { echo 'The installer could not read the Console data volume format. Confirm access to the attached volume on the EC2 instance before retrying.' >&2; exit 1; }
if [ -z "$SETUP_FSTYPE" ]; then
  SETUP_SIGNATURES=$(sudo wipefs --no-act --noheadings --output TYPE "$SETUP_DEVICE")
  [ -z "$SETUP_SIGNATURES" ] || { echo 'The Console data volume has an existing disk signature. It was not formatted. Ask the EC2 operator to verify the published deployment volume before continuing.' >&2; exit 1; }
  [ -z "$(lsblk -nro MOUNTPOINTS "$SETUP_DEVICE" | tr -d '[:space:]')" ] || { echo 'The selected Console data volume is already mounted. Have the EC2 operator confirm its current use before continuing. It was not formatted.' >&2; exit 1; }
  sudo mkfs.xfs "$SETUP_DEVICE"
else
  [ "$SETUP_FSTYPE" = xfs ] || { echo 'The Console data volume uses a filesystem other than XFS. The existing data is retained. Ask the EC2 operator to verify the recorded volume ID and recover the original Console data volume.' >&2; exit 1; }
fi
SETUP_UUID=$(sudo blkid -s UUID -o value "$SETUP_DEVICE")
[ -n "$SETUP_UUID" ] || { echo 'Could not read the Console volume filesystem UUID. Check the attached volume using lsblk and blkid before starting Console.' >&2; exit 1; }
sudo mkdir -p /data
if mountpoint -q /data; then
  [ "$(findmnt -n -o UUID --target /data)" = "$SETUP_UUID" ] || { echo '/data is mounted from a different volume. Confirm the original Console data volume and mount with the EC2 operator before starting Console.' >&2; exit 1; }
else
  [ -z "$(sudo ls -A /data)" ] || { echo '/data contains files before mounting the Console volume. Ask the EC2 operator to verify its contents and the expected mount before continuing.' >&2; exit 1; }
fi
SETUP_FSTAB_LINE="UUID=$SETUP_UUID /data xfs defaults,nofail 0 2"
if grep -Eq '^[^#]+[[:space:]]/data[[:space:]]' /etc/fstab; then
  grep -Fxq "$SETUP_FSTAB_LINE" /etc/fstab || { echo '/etc/fstab already has a different entry for /data. Compare the configured UUID with the original Console data volume before continuing.' >&2; exit 1; }
else
  sudo cp -a /etc/fstab "/etc/fstab.automq-backup-$(date +%s)"
  printf '%s\n' "$SETUP_FSTAB_LINE" | sudo tee -a /etc/fstab >/dev/null
fi
sudo systemctl daemon-reload
mountpoint -q /data || sudo mount /data
[ "$(findmnt -n -o UUID --target /data)" = "$SETUP_UUID" ] || { echo 'Could not confirm the reviewed Console volume at /data. Ask the EC2 operator to check the attachment and mount. Console startup has not been requested.' >&2; exit 1; }
sudo install -d -m 0700 /data/automq-console
