# Sourced by docker-entrypoint.sh, as root, before the privilege drop.
#
# NVENC needs NVIDIA user-space libraries whose version is EXACTLY the kernel
# module the host has loaded; one release apart and NVML refuses with "driver/
# library version mismatch". The nvidia runtime normally injects them, but a
# host can ship the two halves out of step: QNAP QTS 6.1 installs a 575 kernel
# module while its GPU Runtime package carries 580 libraries, so every GPU
# container fails at create and never starts. Passing /dev/nvidia* in without
# the runtime gets the container up; this supplies the matching libraries.
#
# Libraries come from NVIDIA's own driver package for the loaded version and
# are cached in /config/nvidia/<version>, so this downloads once per driver
# version. Anything that goes wrong here leaves NVENC unavailable and the boot
# probe falls back to the CPU - it never stops the container from starting.
# NVIDIA_LIB_FETCH=false turns the download off.

nvidia_libs() {
  [ -r /proc/driver/nvidia/version ] || return 0
  # First dotted number on the NVRM line; "x86_64" sits before it and has no dot.
  v="$(sed -n 1p /proc/driver/nvidia/version | grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1)"
  [ -n "$v" ] || return 0
  # The runtime already injected libraries for this exact driver: nothing to do.
  if ldconfig -p 2>/dev/null | grep -q "libcuda.so.$v\$"; then
    return 0
  fi
  dir="${CONFIG_DIR:-/config}/nvidia/$v"
  if [ ! -f "$dir/libcuda.so.$v" ] && [ "${NVIDIA_LIB_FETCH:-true}" != "false" ]; then
    echo "transcodearr: host NVIDIA driver is $v and no matching libraries are present, fetching them from NVIDIA"
    tmp="${CONFIG_DIR:-/config}/nvidia/.tmp-$v"
    rm -rf "$tmp" "$dir.new"
    mkdir -p "$tmp" "$dir.new"
    # A per-read timeout and retries: a stalled download with no timeout was
    # seen to hang here forever, which is a container that never starts.
    if python3 - "https://us.download.nvidia.com/XFree86/Linux-x86_64/$v/NVIDIA-Linux-x86_64-$v.run" "$tmp/d.run" <<'PY'
import shutil, sys, urllib.request
for attempt in range(3):
    try:
        with urllib.request.urlopen(sys.argv[1], timeout=60) as r, open(sys.argv[2], "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        sys.exit(0)
    except Exception as e:
        print(f"transcodearr: NVIDIA download attempt {attempt + 1} failed: {e}", flush=True)
sys.exit(1)
PY
    # -x verifies the package's own checksum before extracting.
    then sh "$tmp/d.run" -x --target "$tmp/x" > /dev/null 2>&1 || true
    fi
    for l in libcuda libnvidia-encode libnvcuvid libnvidia-ml libnvidia-ptxjitcompiler \
             libnvidia-nvvm libnvidia-gpucomp libnvidia-allocator libnvidia-opticalflow; do
      [ -f "$tmp/x/$l.so.$v" ] || continue
      cp "$tmp/x/$l.so.$v" "$dir.new/"
      ln -sf "$l.so.$v" "$dir.new/$l.so.1"
      ln -sf "$l.so.1" "$dir.new/$l.so"
    done
    [ -f "$tmp/x/nvidia-smi" ] && cp "$tmp/x/nvidia-smi" "$dir.new/"
    if [ -f "$dir.new/libcuda.so.$v" ]; then
      mv "$dir.new" "$dir"
      echo "transcodearr: NVIDIA $v libraries installed in $dir"
    else
      echo "transcodearr: could not get NVIDIA $v libraries; NVENC will be unavailable and encoding falls back to the CPU"
    fi
    rm -rf "$tmp" "$dir.new"
  fi
  if [ -f "$dir/libcuda.so.$v" ]; then
    LD_LIBRARY_PATH="$dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    PATH="$dir:$PATH"
    export LD_LIBRARY_PATH PATH
  fi
}
