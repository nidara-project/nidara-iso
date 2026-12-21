#!/usr/bin/env bash
# Install only into a new virtual disk. No physical drives, network or host shares.
set -euo pipefail
[[ $EUID != 0 ]] || { echo "Run QEMU as an ordinary user." >&2; exit 1; }
usage() {
    echo "Usage: $0 install IMAGE.iso NEW_DIRECTORY | $0 boot DIRECTORY" >&2
    exit 2
}
media=()
case "${1:-}" in
    install)
        [[ $# == 3 && -f $2 && ! -e $3 ]] || usage
        iso=$(realpath -- "$2")
        [[ $iso != *,* ]] || usage
        mkdir -m700 -- "$3"
        cd -- "$3"
        cp /usr/share/edk2/x64/OVMF_VARS.4m.fd vars.fd
        qemu-img create -f qcow2 disk.qcow2 32G
        media=(-cdrom "$iso" -boot order=d)
        ;;
    boot)
        [[ $# == 2 ]] || usage
        cd -- "$2"
        [[ -f disk.qcow2 && ! -L disk.qcow2 && -f vars.fd && ! -L vars.fd ]] || usage
        ;;
    *) usage ;;
esac
exec qemu-system-x86_64 -name "Nidara offline" -machine q35,accel=kvm:tcg \
    -cpu max -smp 2 -m 4096 -nic none -vga virtio -no-reboot \
    -smbios type=1,manufacturer=QEMU,product=NidaraOfflineTest \
    -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/x64/OVMF_CODE.4m.fd \
    -drive if=pflash,format=raw,file=vars.fd \
    -drive if=none,id=target,format=qcow2,file=disk.qcow2 \
    -device virtio-blk-pci,drive=target,serial=NIDARA-QEMU-TEST "${media[@]}"
