package com.capswriter.tkm.ime.permission;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * 麦克风权限状态机的确定性单测：拒绝/撤销都有明示状态，可再次请求的判定正确。
 */
public class MicPermissionStateTest {

    @Test
    public void initialStateIsUnknown() {
        MicPermissionState s = new MicPermissionState();
        assertEquals(MicPermissionState.Status.UNKNOWN, s.status());
        assertFalse(s.isGranted());
        assertTrue(s.canRequestAgain());
        assertFalse(s.needsSettings());
    }

    @Test
    public void grantedAfterRequest() {
        MicPermissionState s = new MicPermissionState();
        s.onRequestStarted();
        assertTrue(s.isRequestInFlight());
        s.onRequestResult(true, false);
        assertEquals(MicPermissionState.Status.GRANTED, s.status());
        assertTrue(s.isGranted());
        assertFalse(s.canRequestAgain());
        assertFalse(s.isRequestInFlight());
    }

    @Test
    public void deniedCanAskAgain() {
        MicPermissionState s = new MicPermissionState();
        s.onRequestStarted();
        s.onRequestResult(false, true);
        assertEquals(MicPermissionState.Status.DENIED, s.status());
        assertFalse(s.isGranted());
        assertTrue(s.canRequestAgain());
        assertFalse(s.needsSettings());
    }

    @Test
    public void permanentlyDeniedNeedsSettings() {
        MicPermissionState s = new MicPermissionState();
        s.onRequestStarted();
        s.onRequestResult(false, false);
        assertEquals(MicPermissionState.Status.BLOCKED, s.status());
        assertFalse(s.canRequestAgain());
        assertTrue(s.needsSettings());
    }

    @Test
    public void revokedDetectedOnSystemCheck() {
        MicPermissionState s = new MicPermissionState();
        s.onRequestResult(true, false);
        assertTrue(s.isGranted());
        // 用户在系统设置里关掉了
        s.onSystemCheck(false);
        assertEquals(MicPermissionState.Status.REVOKED, s.status());
        assertFalse(s.isGranted());
    }

    @Test
    public void systemCheckGrants() {
        MicPermissionState s = new MicPermissionState();
        s.onSystemCheck(true);
        assertEquals(MicPermissionState.Status.GRANTED, s.status());
    }

    @Test
    public void systemCheckDoesNotDowngradeBlocked() {
        MicPermissionState s = new MicPermissionState();
        s.onRequestResult(false, false);
        s.onSystemCheck(false);
        assertEquals(MicPermissionState.Status.BLOCKED, s.status());
    }

    @Test
    public void labelsAreExplicit() {
        MicPermissionState s = new MicPermissionState();
        assertTrue(s.label().contains("尚未授予"));
        s.onRequestResult(true, false);
        assertTrue(s.label().contains("已授予"));
        s.onRequestResult(false, true);
        assertTrue(s.label().contains("被拒绝"));
        s.onRequestResult(false, false);
        assertTrue(s.label().contains("永久拒绝"));
        s.onRequestResult(true, false);
        s.onSystemCheck(false);
        assertTrue(s.label().contains("撤销"));
    }
}
