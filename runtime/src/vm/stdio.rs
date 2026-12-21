//! Standard stream buffering and the shared stdin request queue.

use std::collections::BTreeMap;
use std::io::{self, BufRead, BufWriter, IsTerminal, Read, Write};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;

use super::error::{ErrorKind, RuntimeError};
use super::exec::{Completion, Vm};
use super::fs::{IoValue, failure, ok};
use super::link::NativeFn;
use super::value::{PromiseData, Value};

const BLOCK_SIZE: usize = 8192;
const MAX_READ: u64 = 2_147_483_647;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Default,
    Unbuffered,
    Line,
    Block,
}

pub(super) struct Output<W> {
    host: W,
    default: Mode,
    mode: Mode,
    pending: BTreeMap<u64, Vec<u8>>,
}

impl<W: Write> Output<W> {
    fn new(host: W, default: Mode) -> Self {
        Self {
            host,
            default,
            mode: Mode::Default,
            pending: BTreeMap::new(),
        }
    }

    fn mode(&self) -> Mode {
        if self.mode == Mode::Default {
            self.default
        } else {
            self.mode
        }
    }

    fn write(&mut self, vm_id: u64, data: &[u8]) -> io::Result<()> {
        if data.is_empty() {
            return Ok(());
        }
        match self.mode() {
            Mode::Unbuffered => {
                self.host.write_all(data)?;
                self.host.flush()
            }
            Mode::Block => {
                let pending = self.pending.entry(vm_id).or_default();
                pending.extend_from_slice(data);
                if pending.len() >= BLOCK_SIZE {
                    self.flush(vm_id)?;
                }
                Ok(())
            }
            Mode::Line => {
                if let Some(newline) = data.iter().rposition(|&b| b == b'\n') {
                    let (complete, tail) = data.split_at(newline + 1);
                    self.pending
                        .entry(vm_id)
                        .or_default()
                        .extend_from_slice(complete);
                    self.drain(vm_id)?;
                    if self.mode == Mode::Line {
                        self.host.flush()?;
                    }
                    if !tail.is_empty() {
                        self.pending
                            .entry(vm_id)
                            .or_default()
                            .extend_from_slice(tail);
                    }
                } else {
                    self.pending
                        .entry(vm_id)
                        .or_default()
                        .extend_from_slice(data);
                }
                Ok(())
            }
            Mode::Default => unreachable!(),
        }
    }

    fn drain(&mut self, vm_id: u64) -> io::Result<()> {
        if let Some(data) = self.pending.remove(&vm_id) {
            self.host.write_all(&data)?;
        }
        Ok(())
    }

    fn flush(&mut self, vm_id: u64) -> io::Result<()> {
        self.drain(vm_id)?;
        self.host.flush()
    }

    fn set_buffering(&mut self, mode: Mode) -> io::Result<()> {
        while let Some((&vm_id, _)) = self.pending.first_key_value() {
            self.drain(vm_id)?;
        }
        self.host.flush()?;
        self.mode = mode;
        Ok(())
    }
}

pub(super) struct Outputs {
    stdout: Output<BufWriter<io::Stdout>>,
    stderr: Output<io::Stderr>,
}

impl Default for Outputs {
    fn default() -> Self {
        Self {
            stdout: Output::new(BufWriter::new(io::stdout()), Mode::Line),
            stderr: Output::new(io::stderr(), Mode::Unbuffered),
        }
    }
}

impl Outputs {
    pub fn write_stdout(&mut self, vm_id: u64, data: &[u8]) -> io::Result<()> {
        self.stdout.write(vm_id, data)
    }

    pub fn flush_stdout(&mut self, vm_id: u64, implicit: bool) -> io::Result<()> {
        if implicit && self.stdout.mode != Mode::Default {
            return Ok(());
        }
        self.stdout.flush(vm_id)
    }

    pub fn flush_vm(&mut self, vm_id: u64) {
        let _ = self.stdout.flush(vm_id);
        let _ = self.stderr.flush(vm_id);
    }
}

#[derive(Clone, Copy)]
pub(super) enum ReadRequest {
    LegacyLine,
    Line,
    Text,
    Bytes(usize),
}

type Done = mpsc::Sender<(u64, Completion)>;
type InputRequest = (u64, Done, ReadRequest);

#[derive(Default)]
pub(super) struct StdinReader {
    requests: Mutex<Option<mpsc::Sender<InputRequest>>>,
    state: Arc<Mutex<InputState>>,
}

#[derive(Default)]
struct InputState {
    pending: usize,
    #[cfg(unix)]
    raw: Option<libc::termios>,
}

struct InputError(&'static str, &'static str);

impl StdinReader {
    pub fn request(&self, id: u64, done: Done, operation: ReadRequest) {
        let mut requests = self.requests.lock().unwrap();
        let requests = requests.get_or_insert_with(|| {
            let (tx, rx) = mpsc::channel::<InputRequest>();
            let state = self.state.clone();
            thread::spawn(move || {
                while let Ok((id, done, operation)) = rx.recv() {
                    let completion = read_stdin(operation);
                    let mut state = state.lock().unwrap();
                    state.pending -= 1;
                    let _ = done.send((id, completion));
                }
            });
            tx
        });
        let mut state = self.state.lock().unwrap();
        state.pending += 1;
        if requests.send((id, done, operation)).is_err() {
            state.pending -= 1;
        }
    }

    #[cfg(unix)]
    fn with_terminal(
        &self,
        action: impl FnOnce(&mut InputState) -> io::Result<()>,
    ) -> Result<(), InputError> {
        let mut state = self.state.lock().unwrap();
        if !io::stdin().is_terminal() {
            return Err(InputError("not_terminal", "stdin is not a terminal"));
        }
        if state.pending != 0 {
            return Err(InputError("busy", "a stdin read is pending"));
        }
        action(&mut state).map_err(|_| InputError("other", "standard stream operation failed"))
    }

    fn discard(&self) -> Result<(), InputError> {
        #[cfg(unix)]
        return self.with_terminal(|_| {
            // SAFETY: fd 0 refers to stdin, checked above. tcflush takes no pointers.
            os_result(unsafe { libc::tcflush(libc::STDIN_FILENO, libc::TCIFLUSH) })
        });
        #[cfg(not(unix))]
        Err(InputError(
            "unsupported",
            "terminal control is unavailable on this platform",
        ))
    }

    fn enter_raw(&self) -> Result<(), InputError> {
        #[cfg(unix)]
        {
            // Check and change the mode under the same lock as request submission.
            let mut state = self.state.lock().unwrap();
            if state.raw.is_some() {
                return Err(InputError("busy", "stdin is already in raw mode"));
            }
            if !io::stdin().is_terminal() {
                return Err(InputError("not_terminal", "stdin is not a terminal"));
            }
            if state.pending != 0 {
                return Err(InputError("busy", "a stdin read is pending"));
            }
            // SAFETY: tcgetattr initializes the pointed-to struct on success.
            let mut original = std::mem::MaybeUninit::<libc::termios>::uninit();
            let changed = (|| {
                os_result(unsafe { libc::tcgetattr(libc::STDIN_FILENO, original.as_mut_ptr()) })?;
                let original = unsafe { original.assume_init() };
                let mut raw = original;
                unsafe { libc::cfmakeraw(&mut raw) };
                raw.c_cc[libc::VMIN] = 1;
                raw.c_cc[libc::VTIME] = 0;
                os_result(unsafe { libc::tcsetattr(libc::STDIN_FILENO, libc::TCSANOW, &raw) })?;
                state.raw = Some(original);
                Ok::<_, io::Error>(())
            })();
            changed.map_err(|_| InputError("other", "standard stream operation failed"))
        }
        #[cfg(not(unix))]
        Err(InputError(
            "unsupported",
            "terminal control is unavailable on this platform",
        ))
    }

    fn leave_raw(&self) -> Result<(), InputError> {
        #[cfg(unix)]
        {
            let mut state = self.state.lock().unwrap();
            if let Some(original) = &state.raw {
                // SAFETY: original was initialized by tcgetattr and is live for this call.
                os_result(unsafe { libc::tcsetattr(libc::STDIN_FILENO, libc::TCSANOW, original) })
                    .map_err(|_| InputError("other", "standard stream operation failed"))?;
                state.raw = None;
            }
        }
        Ok(())
    }

    pub fn restore(&self) {
        let _ = self.leave_raw();
    }
}

impl Drop for StdinReader {
    fn drop(&mut self) {
        self.restore();
    }
}

#[cfg(unix)]
fn os_result(result: libc::c_int) -> io::Result<()> {
    if result == -1 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(unix)]
struct TerminalInput;

#[cfg(unix)]
impl Read for TerminalInput {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        loop {
            // SAFETY: buf is a writable slice of buf.len() bytes; fd 0 is stdin.
            let size =
                unsafe { libc::read(libc::STDIN_FILENO, buf.as_mut_ptr().cast(), buf.len()) };
            if size >= 0 {
                return Ok(size as usize);
            }
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error);
            }
        }
    }
}

fn read_data(operation: ReadRequest) -> io::Result<Vec<u8>> {
    let stdin = io::stdin();
    let mut data = Vec::new();
    #[cfg(unix)]
    if stdin.is_terminal() {
        // A one-byte line buffer leaves unread terminal data in the kernel.
        let mut terminal = io::BufReader::with_capacity(1, TerminalInput);
        match operation {
            ReadRequest::LegacyLine | ReadRequest::Line => {
                terminal.read_until(b'\n', &mut data)?;
            }
            ReadRequest::Text => {
                TerminalInput.read_to_end(&mut data)?;
            }
            ReadRequest::Bytes(max) => {
                return read_bytes(TerminalInput, max);
            }
        }
        return Ok(data);
    }
    let mut input = stdin.lock();
    match operation {
        ReadRequest::LegacyLine | ReadRequest::Line => {
            input.read_until(b'\n', &mut data)?;
        }
        ReadRequest::Text => {
            input.read_to_end(&mut data)?;
        }
        ReadRequest::Bytes(max) => {
            return read_bytes(input, max);
        }
    }
    Ok(data)
}

fn read_bytes(mut input: impl Read, max: usize) -> io::Result<Vec<u8>> {
    if max == 0 {
        return Ok(Vec::new());
    }
    let mut data = vec![0; max.min(BLOCK_SIZE)];
    loop {
        match input.read(&mut data) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            result => {
                data.truncate(result?);
                return Ok(data);
            }
        }
    }
}

fn read_stdin(operation: ReadRequest) -> Completion {
    let data = read_data(operation).map_err(|_| InputError("other", "could not read stdin"));
    if matches!(operation, ReadRequest::Bytes(_)) {
        return Completion::Value(read_result(data.map(IoValue::Bytes)));
    }
    let line = data.and_then(|data| {
        String::from_utf8(data).map_err(|_| InputError("invalid_utf8", "input is not valid UTF-8"))
    });
    if matches!(operation, ReadRequest::Text) {
        return Completion::Value(read_result(line.map(IoValue::Str)));
    }
    let line = line.and_then(|mut text| {
        if text.is_empty() {
            return Err(InputError("end_of_input", "end of input"));
        }
        if text.ends_with('\n') {
            text.pop();
            if text.ends_with('\r') {
                text.pop();
            }
        }
        Ok(text)
    });
    if matches!(operation, ReadRequest::LegacyLine) {
        Completion::Line(line.ok())
    } else {
        Completion::Value(read_result(line.map(IoValue::Str)))
    }
}

fn read_result(result: Result<IoValue, InputError>) -> IoValue {
    match result {
        Ok(value) => ok(value),
        Err(InputError(kind, message)) => failure(kind, message),
    }
}

fn output<W: Write>(out: &mut Output<W>, vm_id: u64, native: NativeFn, args: &[Value]) -> IoValue {
    let result = match native {
        NativeFn::IoStreamWrite => match &args[1] {
            Value::Str(text) => out.write(vm_id, text.as_bytes()),
            Value::Bytes(data) => out.write(vm_id, &data.borrow()),
            _ => return failure("invalid_data", "expected String or Bytes"),
        },
        NativeFn::IoStreamFlush => out.flush(vm_id),
        NativeFn::IoStreamSetBuffering => match &args[1] {
            Value::Str(mode) => out.set_buffering(match mode.as_ref() {
                "unbuffered" => Mode::Unbuffered,
                "line" => Mode::Line,
                "block" => Mode::Block,
                _ => return failure("invalid_mode", "invalid buffering mode"),
            }),
            _ => return failure("invalid_mode", "invalid buffering mode"),
        },
        NativeFn::IoStreamGetBuffering => {
            let name = match out.mode() {
                Mode::Unbuffered => "unbuffered",
                Mode::Line => "line",
                Mode::Block => "block",
                Mode::Default => unreachable!(),
            };
            return ok(IoValue::Str(name.to_owned()));
        }
        _ => unreachable!(),
    };
    read_result(
        result
            .map(|()| IoValue::None)
            .map_err(|_| InputError("other", "standard stream operation failed")),
    )
}

pub(super) fn call(vm: &mut Vm, native: NativeFn, args: &[Value]) -> Result<Value, RuntimeError> {
    let stream = match args.first() {
        Some(Value::Str(stream)) => stream.as_ref(),
        _ => "",
    };
    let value = match native {
        NativeFn::IoPrintFlush => {
            let Value::Bool(enabled) = args[0] else {
                return Err(RuntimeError::with_kind(
                    "print: flust must be a Bool",
                    ErrorKind::TypeMismatch,
                ));
            };
            if enabled
                && vm
                    .rt
                    .outputs
                    .lock()
                    .unwrap()
                    .flush_stdout(vm.vm_id, false)
                    .is_err()
            {
                return Err(RuntimeError::with_kind(
                    "print: could not flush stdout",
                    ErrorKind::InputError,
                ));
            }
            return Ok(Value::None);
        }
        NativeFn::IoStreamIsTerminal => {
            return Ok(Value::Bool(match stream {
                "stdin" => io::stdin().is_terminal(),
                "stdout" => io::stdout().is_terminal(),
                "stderr" => io::stderr().is_terminal(),
                _ => false,
            }));
        }
        NativeFn::IoStreamReadLine | NativeFn::IoStreamReadAll | NativeFn::IoStreamReadBytes => {
            let promise = PromiseData::new_pending();
            let request = match native {
                NativeFn::IoStreamReadLine => {
                    if !matches!(&args[0], Value::Str(_)) {
                        promise.borrow_mut().settled =
                            Some(failure("invalid_data", "prompt must be a String").into_value());
                        return Ok(Value::Promise(promise));
                    }
                    let mut out = vm.rt.outputs.lock().unwrap();
                    if out
                        .write_stdout(vm.vm_id, stream.as_bytes())
                        .and_then(|()| out.flush_stdout(vm.vm_id, false))
                        .is_err()
                    {
                        promise.borrow_mut().settled =
                            Some(failure("other", "could not write or flush stdout").into_value());
                        return Ok(Value::Promise(promise));
                    }
                    ReadRequest::Line
                }
                NativeFn::IoStreamReadAll => ReadRequest::Text,
                _ => {
                    let max = match &args[0] {
                        Value::Number(number)
                            if !number.is_negative()
                                && number <= &crate::decimal::Decimal::from_u64(MAX_READ) =>
                        {
                            number
                                .to_sign_u64()
                                .and_then(|(neg, n)| (!neg).then_some(n))
                        }
                        _ => None,
                    };
                    let Some(max) = max else {
                        promise.borrow_mut().settled = Some(
                            failure(
                                "invalid_limit",
                                "max_bytes must be a whole number from 0 to 2147483647",
                            )
                            .into_value(),
                        );
                        return Ok(Value::Promise(promise));
                    };
                    ReadRequest::Bytes(max as usize)
                }
            };
            vm.request_stdin(promise.clone(), request);
            return Ok(Value::Promise(promise));
        }
        NativeFn::IoStreamDiscard => read_result(vm.rt.stdin.discard().map(|()| IoValue::None)),
        NativeFn::IoStreamEnterRaw => read_result(vm.rt.stdin.enter_raw().map(|()| IoValue::None)),
        NativeFn::IoStreamLeaveRaw => read_result(vm.rt.stdin.leave_raw().map(|()| IoValue::None)),
        _ => {
            let mut outputs = vm.rt.outputs.lock().unwrap();
            match stream {
                "stdout" => output(&mut outputs.stdout, vm.vm_id, native, args),
                "stderr" => output(&mut outputs.stderr, vm.vm_id, native, args),
                _ => failure("invalid_stream", "expected stdout or stderr"),
            }
        }
    };
    Ok(value.into_value())
}
