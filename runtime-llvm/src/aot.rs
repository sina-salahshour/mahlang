//! Loads native code emitted by the bundle builder.

use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::os::unix::ffi::OsStrExt;
use std::ptr::NonNull;

use crate::abi::{self, EntryPoint};

unsafe extern "C" {
    fn dlopen(path: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(handle: *mut c_void, name: *const c_char) -> *mut c_void;
    fn dlclose(handle: *mut c_void) -> c_int;
}

pub(super) struct NativeImage(NonNull<c_void>);

impl NativeImage {
    pub(super) fn load(bytecode: &[u8]) -> Option<Self> {
        const RTLD_NOW: c_int = 2;
        // The bundle extracts the image beside the launcher binary.
        let path = std::env::current_exe().ok()?.with_file_name("program.so");
        let path = CString::new(path.as_os_str().as_bytes()).ok()?;
        // SAFETY: the bundle builder emits immutable data symbols with these
        // layouts. The cache keeps the image and launcher together.
        unsafe {
            let image = Self(NonNull::new(dlopen(path.as_ptr(), RTLD_NOW))?);
            let version = image
                .symbol(c"mah_native_abi")?
                .cast::<u64>()
                .as_ptr()
                .read();
            if version != abi::VERSION {
                return None;
            }
            let len = image
                .symbol(c"mah_bytecode_size")?
                .cast::<u64>()
                .as_ptr()
                .read();
            let data = image.symbol(c"mah_bytecode")?.cast::<u8>();
            if len != bytecode.len() as u64
                || std::slice::from_raw_parts(data.as_ptr(), bytecode.len()) != bytecode
            {
                return None;
            }
            Some(image)
        }
    }

    fn symbol(&self, name: &CStr) -> Option<NonNull<c_void>> {
        // SAFETY: this handle is live and name is NUL terminated.
        NonNull::new(unsafe { dlsym(self.0.as_ptr(), name.as_ptr()) })
    }

    pub(super) fn entry(&self, name: &CStr) -> Option<EntryPoint> {
        // SAFETY: the emitter uses this C signature for every mah_function
        // symbol. The entry points are used only while this image is live.
        Some(unsafe { std::mem::transmute::<*mut c_void, EntryPoint>(self.symbol(name)?.as_ptr()) })
    }
}

impl Drop for NativeImage {
    fn drop(&mut self) {
        // SAFETY: this object owns the handle and no entry points escape it.
        unsafe { dlclose(self.0.as_ptr()) };
    }
}
