/* Windows x64 portable launcher. No Python installation or registry changes. */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <shlobj.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

#define CAPACITY 32768

static int quiet_errors(void) {
    wchar_t value[4];
    return GetEnvironmentVariableW(L"DAYANSYNCMONITOR_NONINTERACTIVE", value, 4) == 1 && value[0] == L'1';
}

static int fail(const wchar_t *message, DWORD code) {
    wchar_t description[1024] = {0}, text[4096] = {0};
    FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS,
                   NULL, code, 0, description, 1024, NULL);
    _snwprintf(text, 4095, L"%ls\n\nWindows error %lu: %ls", message, (unsigned long)code, description);
    if (!quiet_errors()) MessageBoxW(NULL, text, L"DayanSyncMonitor", MB_OK | MB_ICONERROR);
    return 1;
}

static int append(wchar_t *path, const wchar_t *suffix) {
    size_t before = wcslen(path), extra = wcslen(suffix);
    if (before + extra >= CAPACITY) return 0;
    memcpy(path + before, suffix, (extra + 1) * sizeof(wchar_t));
    return 1;
}

static int ensure_directory(const wchar_t *path) {
    if (CreateDirectoryW(path, NULL)) return 1;
    return GetLastError() == ERROR_ALREADY_EXISTS &&
           (GetFileAttributesW(path) & FILE_ATTRIBUTE_DIRECTORY) != 0;
}

static int log_path(wchar_t *path) {
    wchar_t base[MAX_PATH];
    if (FAILED(SHGetFolderPathW(NULL, CSIDL_LOCAL_APPDATA | CSIDL_FLAG_CREATE,
                              NULL, SHGFP_TYPE_CURRENT, base))) {
        DWORD length = GetTempPathW(MAX_PATH, base);
        if (!length || length >= MAX_PATH) return 0;
    }
    wcscpy(path, base);
    size_t length = wcslen(path);
    if (length && path[length - 1] == L'\\') path[length - 1] = 0;
    if (!append(path, L"\\Dayan") || !ensure_directory(path)) return 0;
    if (!append(path, L"\\DayanSyncMonitor") || !ensure_directory(path)) return 0;
    if (!append(path, L"\\logs") || !ensure_directory(path)) return 0;
    SYSTEMTIME time;
    GetLocalTime(&time);
    wchar_t name[128];
    _snwprintf(name, 127, L"\\launcher-%04u%02u%02u-%02u%02u%02u-%lu.log",
               time.wYear, time.wMonth, time.wDay, time.wHour, time.wMinute,
               time.wSecond, (unsigned long)GetCurrentProcessId());
    return append(path, name);
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR arguments, int show) {
    (void)instance; (void)previous; (void)show;
    wchar_t *root = calloc(CAPACITY, sizeof(wchar_t));
    wchar_t *python = calloc(CAPACITY, sizeof(wchar_t));
    wchar_t *entry = calloc(CAPACITY, sizeof(wchar_t));
    wchar_t *log = calloc(CAPACITY, sizeof(wchar_t));
    if (!root || !python || !entry || !log) return fail(L"Unable to allocate launcher paths.", ERROR_NOT_ENOUGH_MEMORY);
    DWORD length = GetModuleFileNameW(NULL, root, CAPACITY);
    if (!length || length >= CAPACITY) return fail(L"Unable to locate DayanSyncMonitor.exe.", GetLastError());
    wchar_t *slash = wcsrchr(root, L'\\');
    if (!slash) return fail(L"The portable application path is invalid.", ERROR_BAD_PATHNAME);
    *slash = 0;
    wcscpy(python, root); wcscpy(entry, root);
    if (!append(python, L"\\runtime\\pythonw.exe") ||
        !append(entry, L"\\app\\portable_entry.py"))
        return fail(L"The portable application path is too long.", ERROR_FILENAME_EXCED_RANGE);
    DWORD py_attributes = GetFileAttributesW(python), app_attributes = GetFileAttributesW(entry);
    if (py_attributes == INVALID_FILE_ATTRIBUTES || py_attributes & FILE_ATTRIBUTE_DIRECTORY ||
        app_attributes == INVALID_FILE_ATTRIBUTES || app_attributes & FILE_ATTRIBUTE_DIRECTORY)
        return fail(L"The portable package is incomplete. Extract the entire ZIP before starting DayanSyncMonitor.exe.", ERROR_FILE_NOT_FOUND);
    if (!log_path(log)) return fail(L"Unable to create the user application log directory.", GetLastError());
    SECURITY_ATTRIBUTES security = { sizeof(SECURITY_ATTRIBUTES), NULL, TRUE };
    HANDLE output = CreateFileW(log, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                &security, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    if (output == INVALID_HANDLE_VALUE) return fail(L"Unable to create the application startup log.", GetLastError());
    HANDLE input = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                               &security, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (input == INVALID_HANDLE_VALUE) {
        DWORD error = GetLastError(); CloseHandle(output);
        return fail(L"Unable to initialize the application input handle.", error);
    }
    size_t size = wcslen(python) + wcslen(entry) + wcslen(arguments) + 10;
    if (size >= CAPACITY) {
        CloseHandle(input); CloseHandle(output);
        return fail(L"The command line is too long.", ERROR_FILENAME_EXCED_RANGE);
    }
    wchar_t *command = calloc(size, sizeof(wchar_t));
    if (!command) {
        CloseHandle(input); CloseHandle(output);
        return fail(L"Unable to allocate the application command line.", ERROR_NOT_ENOUGH_MEMORY);
    }
    /* arguments is the unmodified Windows command-line tail supplied to
       wWinMain. Keep its existing quoting and backslashes byte-for-byte. */
    _snwprintf(command, size - 1, L"\"%ls\" \"%ls\" %ls", python, entry, arguments);
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process = {0};
    startup.cb = sizeof(startup);
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = input;
    startup.hStdOutput = startup.hStdError = output;
    BOOL created = CreateProcessW(python, command, NULL, NULL, TRUE, CREATE_NO_WINDOW,
                                   NULL, root, &startup, &process);
    DWORD error = GetLastError();
    free(command); CloseHandle(input);
    if (!created) {
        CloseHandle(output);
        return fail(L"Unable to start the bundled Python runtime. See the launcher log in LocalAppData\\Dayan\\DayanSyncMonitor\\logs.", error);
    }
    CloseHandle(process.hThread);
    DWORD wait = WaitForSingleObject(process.hProcess, INFINITE), code = 1;
    if (wait == WAIT_OBJECT_0) GetExitCodeProcess(process.hProcess, &code);
    else error = GetLastError();
    CloseHandle(process.hProcess);
    CloseHandle(output);
    free(root); free(python); free(entry); free(log);
    if (wait != WAIT_OBJECT_0) return fail(L"Unable to wait for the application process.", error);
    return (int)code;
}
