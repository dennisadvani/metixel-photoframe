// Samba share + device-password flow (System page → Security → Device
// Password), plus confirming the SMB share actually works FROM THE WORKSTATION
// with the credentials that were just set through the web UI.
//
// Flow:
//   1. Set a throwaway device password via the System page (accepting the
//      custom confirm modal).  The device password is synced to SSH console +
//      Samba share by the backend.
//   2. From THIS workstation, connect to the [metixel-media] SMB share with
//      those credentials and list its contents — proving the share works.
//   3. ALWAYS restore the original device password (default `raspberry`) and
//      verify the share still lists with it.
//
// The workstation side is PLATFORM-SPECIFIC, and BOTH paths are implemented:
//
//   * Windows     — `net use` + `dir`.  Windows caches SMB sessions per user,
//                   so every session and the cached host credential are
//                   dropped first; without that the mapping silently re-uses
//                   the PREVIOUS session and the assertion passes for the
//                   wrong reason.
//   * Linux/macOS — `smbclient -U user%pass -c ls`.  smbclient authenticates
//                   per invocation and keeps no session cache, so there is no
//                   teardown step.  Needs smbclient on the workstation
//                   (`apt install smbclient` / `pacman -S samba`); when it is
//                   absent the test SKIPS with that reason rather than
//                   reporting a false SMB regression.
//
// The frame's device password is assumed to be the default `raspberry` (the
// value the setup script seeds).  If it differs, set `METIXEL_DEVICE_PW`.
// Because guessing wrong would make the "restore" step write a WRONG password
// and poison the device, the test first GATES on the share listing with
// ORIGINAL_DEVICE_PW and skips when it does not (a genuine environment gap —
// the assumed credential is not the frame's).  Caveat: that gate is weak for
// shares with guest access (a wrong password could still list); this share is
// `guest ok = no` (scripts/reconcile.sh), so a successful listing really
// proves the credential.  The share can be overridden with `METIXEL_SMB_SHARE`
// in either form (`\\<host>\<share>` or `//<host>/<share>`).
//
// The restore is fail-loud: if restoring the original password fails, the run
// FAILS with recovery instructions (chained to any original error via
// { cause }) — it never downgrades to a console.warn that leaves the frame
// holding the throwaway password under a green run.
const { test, expect } = require("@playwright/test");
const { execFileSync, execSync } = require("child_process");
const { goToPage, collectErrors, expectNoErrors } = require("./helpers");

const { clearWebPasswordAndRestart } = require("../ssh-utils");

const IS_WINDOWS = process.platform === "win32";

const HOST = process.env.METIXEL_HOST || "192.168.222.122";
const SMB_USER = process.env.METIXEL_SSH_USER || "pi";
// The device password the frame starts with (default seeded by setup script).
const ORIGINAL_DEVICE_PW = process.env.METIXEL_DEVICE_PW || "raspberry";
// A throwaway password used during the test (restored afterwards).
const TEST_DEVICE_PW = "SmbTestPass123!";

// The share as host + name, so each platform can build the form its own client
// wants (Windows UNC `\\host\share`, POSIX `//host/share`).
function parseShare(spec) {
    const match = spec.replace(/\\/g, "/").match(/^\/{2}([^/]+)\/(.+)$/);
    if (!match) throw new Error(`Unrecognised METIXEL_SMB_SHARE: ${JSON.stringify(spec)}`);
    return { host: match[1], share: match[2] };
}
const { host: SHARE_HOST, share: SHARE_NAME } = parseShare(
    process.env.METIXEL_SMB_SHARE || `//${HOST}/metixel-media`
);

// Blocking sleep on the main thread.  Node permits Atomics.wait here (browsers
// do not), so this replaces the old `ping -n 2 127.0.0.1 >nul` trick — which
// was Windows-only and left a stray `nul` file behind when run on Linux.
function sleepSync(ms) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

function hasCommand(name) {
    try {
        execFileSync("sh", ["-c", `command -v ${name}`], { stdio: "pipe", timeout: 5000 });
        return true;
    } catch (_) {
        return false;
    }
}

// smbclient is the POSIX userspace SMB client: no mount, no sudo, no cached
// session.  Without it the POSIX branch cannot run at all.
const SMB_CLIENT_MISSING = !IS_WINDOWS && !hasCommand("smbclient");
const SMB_CLIENT_HINT =
    "smbclient is not installed on this workstation — `apt install smbclient` " +
    "(Debian/Ubuntu) or `pacman -S samba` (Arch)";

/**
 * List the SMB share with the given password, from this workstation.
 *
 * Dispatches on the host platform (see the module header).  Returns true only
 * if the listing is non-empty AND the connection authenticated with `password`.
 *
 * Retried once: an SMB session teardown can be lazy on Windows, and smbd may
 * still be settling after the backend rewrote its passdb.
 *
 * @returns {boolean} true if the share listed successfully with the creds.
 */
function smbShareLists(password) {
    for (let attempt = 0; attempt < 2; attempt++) {
        if (attempt > 0) sleepSync(2000);
        const listed = IS_WINDOWS
            ? smbShareListsWindows(password)
            : smbShareListsPosix(password);
        if (listed) return true;
    }
    return false;
}

/**
 * Windows: map the share with `net use`, list with `dir`, then unmap.
 *
 * Windows caches SMB sessions per user, so every existing session and the
 * cached host credential are dropped first — otherwise the mapping re-uses the
 * previous password and the assertion passes for the wrong reason.
 */
function smbShareListsWindows(password) {
    const share = `\\\\${SHARE_HOST}\\${SHARE_NAME}`;
    const dropSessions = () => {
        // Ignore failures: there may be nothing cached yet.
        try { execSync(`net use * /delete /y`, { stdio: "pipe", timeout: 30000 }); } catch (_) { }
        try { execSync(`cmdkey /delete:${SHARE_HOST}`, { stdio: "pipe", timeout: 30000 }); } catch (_) { }
    };
    dropSessions();
    try {
        execSync(
            `net use "${share}" /persistent:no /user:${SMB_USER} "${password}"`,
            { stdio: "pipe", timeout: 30000 }
        );
        const listing = execSync(
            `dir "${share}" /b`,
            { stdio: "pipe", timeout: 30000, encoding: "utf-8" }
        );
        return listing.trim().length > 0;
    } catch (_) {
        return false;
    } finally {
        dropSessions();
    }
}

/**
 * Linux/macOS: list the share with `smbclient`.
 *
 * Uses execFileSync with an argument vector rather than a shell string, so a
 * password containing shell metacharacters (`!`, `$`, spaces) cannot break out
 * of the command.  smbclient exits non-zero when the session setup is rejected
 * (NT_STATUS_LOGON_FAILURE), so a throw here means "these credentials were
 * refused" — exactly the signal the test needs.  It keeps no credential cache,
 * so no teardown step is required.
 */
function smbShareListsPosix(password) {
    try {
        const listing = execFileSync(
            "smbclient",
            [`//${SHARE_HOST}/${SHARE_NAME}`, "-U", `${SMB_USER}%${password}`, "-c", "ls"],
            { stdio: "pipe", timeout: 30000, encoding: "utf-8" }
        );
        return listing.trim().length > 0;
    } catch (_) {
        return false;
    }
}

async function setDevicePassword(page, password) {
    // The custom confirm modal (#confirm-ok) must be accepted — the JS uses a
    // modal, not a native dialog, so page.on("dialog") would NOT catch it.
    await page.locator("#cfg-device-password").fill(password);
    await page.locator("#cfg-device-password-confirm").fill(password);
    await page.locator("#btn-save-device-password").click();
    await expect(page.locator("#confirm-modal")).toHaveClass(/open/);
    await page.locator("#confirm-ok").click();
    // Content-matched so a stale toast from an earlier test (or the error
    // toast of a FAILED change) cannot make the restore look successful.
    await expect(
        page.locator(".toast", { hasText: "Device password changed" }).first()
    ).toBeVisible();
}

test.describe("samba", () => {
    test.beforeAll(async () => {
        await clearWebPasswordAndRestart();
    });

    test("device password set via UI + SMB share works from workstation", async ({ page }) => {
        test.skip(SMB_CLIENT_MISSING, SMB_CLIENT_HINT);

        // Precondition gate: the restore step writes ORIGINAL_DEVICE_PW back,
        // so if the frame's real password ISN'T that value we would poison the
        // device with a wrong one.  Verify the share lists with it first (the
        // share is `guest ok = no`, so a successful listing proves the
        // credential — see the module header for the guest-access caveat).
        if (!smbShareLists(ORIGINAL_DEVICE_PW)) {
            test.skip(
                true,
                "frame's device password is not the assumed default — set METIXEL_DEVICE_PW"
            );
        }

        const errors = collectErrors(page);
        await goToPage(page, "system");

        // Run the body, capturing (not throwing past) its failure so the
        // restore ALWAYS runs — then surface whichever failed.
        let bodyError = null;
        try {
            // 1. Set the throwaway device password through the web UI.
            await setDevicePassword(page, TEST_DEVICE_PW);
            expectNoErrors(errors);

            // 2. Verify the SMB share lists with the NEW password from the
            //    workstation.  The password change is synchronous server-side.
            expect(
                smbShareLists(TEST_DEVICE_PW),
                "SMB share should be reachable with the UI-set password"
            ).toBe(true);
        } catch (err) {
            bodyError = err;
        }

        // 3. ALWAYS restore, even when the body failed.  The device password
        //    is pushed straight to /etc/shadow and Samba's passdb — it is
        //    not in config.json and cannot be read back — so a failure here
        //    silently leaves the frame holding a test password.  That is
        //    exactly what happened before this was wrapped — and a
        //    console.warn is NOT enough: a green run over a frame stuck on
        //    SmbTestPass123! is the worst outcome, so a restore failure
        //    fails the test with recovery instructions, chained to the
        //    original error so BOTH failures surface.
        let restoreError = null;
        try {
            await setDevicePassword(page, ORIGINAL_DEVICE_PW);
        } catch (err) {
            restoreError = err;
        }
        if (restoreError) {
            throw new Error(
                "Could NOT restore the device password — the frame may still hold the " +
                    `test password (${TEST_DEVICE_PW}). Reset it via System -> Security -> ` +
                    "Device Password, or over SSH: `sudo sh -c 'echo pi:<newpw> | chpasswd'` " +
                    "then `sudo systemctl restart smbd`." +
                    (bodyError ? ` Original failure: ${bodyError.message}` : "") +
                    ` Restore failure: ${restoreError.message}`,
                { cause: bodyError || restoreError }
            );
        }
        if (bodyError) throw bodyError;

        // 4. Confirm the share still works after restoring.
        expect(
            smbShareLists(ORIGINAL_DEVICE_PW),
            "SMB share should be reachable with the restored password"
        ).toBe(true);
    });
});
