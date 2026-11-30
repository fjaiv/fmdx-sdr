set(CMAKE_SYSTEM_NAME Windows)
set(CMAKE_SYSTEM_PROCESSOR x86_64)

set(TOOLCHAIN_PREFIX x86_64-w64-mingw32)
set(CMAKE_C_COMPILER ${TOOLCHAIN_PREFIX}-gcc)
set(CMAKE_CXX_COMPILER ${TOOLCHAIN_PREFIX}-g++)
set(CMAKE_RC_COMPILER ${TOOLCHAIN_PREFIX}-windres)
set(CMAKE_AR ${TOOLCHAIN_PREFIX}-ar)


set(CMAKE_FIND_ROOT_PATH /root/scratchpad/fmdx-win/sysroot /root/scratchpad/fmdx-win/vendor)
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)

# static link the mingw runtime (libgcc/libstdc++/winpthreads) so our DLLs/EXEs
# don't need those shipped separately alongside them. -L vendor/lib: pkg-config-found
# imported targets don't always propagate their library *directory* into the final
# link line (seen with rtl-sdr-blog's libusb-1.0 dependency), so give the linker our
# own vendored lib dir unconditionally rather than rely on that each time.
# -lssp alongside winpthread in the static whole-archive group: some projects (opus) force
# -fstack-protector-strong per-target regardless of our compile flags, which needs __stack_chk_fail
# from libssp at link time -- statically, or it ends up as a stray libssp-0.dll runtime dependency.
set(CMAKE_EXE_LINKER_FLAGS "-static-libgcc -static-libstdc++ -Wl,-Bstatic,--whole-archive -lwinpthread -lssp -Wl,--no-whole-archive -Wl,-Bdynamic -L/root/scratchpad/fmdx-win/vendor/lib")
set(CMAKE_SHARED_LINKER_FLAGS "-static-libgcc -static-libstdc++ -Wl,-Bstatic,--whole-archive -lwinpthread -lssp -Wl,--no-whole-archive -Wl,-Bdynamic -L/root/scratchpad/fmdx-win/vendor/lib")
# Python extension modules (.pyd) and Soapy driver modules are cmake MODULE-type libraries, a
# separate target type from SHARED with its OWN linker-flags variable -- without this, _SoapySDR.pyd
# and librtlsdrSupport.dll silently kept dynamic deps on libwinpthread-1.dll/libstdc++-6.dll instead.
set(CMAKE_MODULE_LINKER_FLAGS "-static-libgcc -static-libstdc++ -Wl,-Bstatic,--whole-archive -lwinpthread -lssp -Wl,--no-whole-archive -Wl,-Bdynamic -L/root/scratchpad/fmdx-win/vendor/lib")
