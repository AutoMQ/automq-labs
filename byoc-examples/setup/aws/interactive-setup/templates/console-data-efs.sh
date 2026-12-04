read -r SETUP_EFS SETUP_ACCESS_POINT < <(python3 -c 'import json; r = json.load(open("console-efs-result.json")); print(r["fileSystemId"], r["accessPointId"])')
[[ "$SETUP_EFS" =~ ^fs-([a-f0-9]{8}|[a-f0-9]{17})$ && "$SETUP_ACCESS_POINT" =~ ^fsap-([a-f0-9]{8}|[a-f0-9]{17})$ ]] || {
  echo 'Restore the EFS preparation receipt for this Console deployment.' >&2
  exit 1
}
SETUP_UUID="$SETUP_EFS:$SETUP_ACCESS_POINT"
SETUP_FSTAB_LINE="$SETUP_EFS:/ /data efs _netdev,nofail,tls,accesspoint=$SETUP_ACCESS_POINT 0 0"
sudo mkdir -p /data
if mountpoint -q /data; then
  [ "$(sudo cat /data/.automq-console-efs 2>/dev/null)" = "$SETUP_UUID" ] || {
    echo '/data is already mounted from an unverified volume. Check the existing mount before proceeding.' >&2
    exit 1
  }
else
  [ -z "$(sudo ls -A /data)" ] || {
    echo '/data has files before mounting EFS. Verify the data directory before proceeding.' >&2
    exit 1
  }
fi
if grep -Eq '^[^#]+[[:space:]]/data[[:space:]]' /etc/fstab; then
  grep -Fxq "$SETUP_FSTAB_LINE" /etc/fstab || {
    echo '/etc/fstab has a different /data entry. Restore the reviewed EFS mount before proceeding.' >&2
    exit 1
  }
else
  printf '%s\n' "$SETUP_FSTAB_LINE" | sudo tee -a /etc/fstab >/dev/null
fi
mountpoint -q /data || sudo mount /data
[ "$(findmnt -n -o FSTYPE --mountpoint /data)" = nfs4 ]
if sudo test -e /data/.automq-console-efs; then
  [ "$(sudo cat /data/.automq-console-efs)" = "$SETUP_UUID" ]
else
  printf '%s\n' "$SETUP_UUID" | sudo tee /data/.automq-console-efs >/dev/null
fi
sudo mkdir -p /data/automq-console
sudo chmod 0700 /data/automq-console
