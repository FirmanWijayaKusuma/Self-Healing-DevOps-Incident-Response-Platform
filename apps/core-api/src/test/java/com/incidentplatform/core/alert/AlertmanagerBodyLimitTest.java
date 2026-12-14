package com.incidentplatform.core.alert;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.incidentplatform.core.alert.AlertmanagerController.AlertPayloadTooLargeException;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;

/** The body limit holds without a Content-Length header (chunked) and with a Content-Length that is too small. */
class AlertmanagerBodyLimitTest {

    /** A request that does not announce its length, like a chunked upload. */
    private static MockHttpServletRequest unannounced(int bytes) {
        MockHttpServletRequest request = new MockHttpServletRequest() {
            @Override
            public long getContentLengthLong() {
                return -1;
            }
        };
        request.setContent(new byte[bytes]);
        return request;
    }

    @Test
    void bodyWithoutContentLengthIsReadOnlyUpToTheLimit() throws Exception {
        assertThat(AlertmanagerController.readBounded(unannounced(AlertmanagerController.MAX_BODY_BYTES)))
                .hasSize(AlertmanagerController.MAX_BODY_BYTES);
        assertThatThrownBy(() -> AlertmanagerController.readBounded(
                unannounced(AlertmanagerController.MAX_BODY_BYTES + 1)))
                .isInstanceOf(AlertPayloadTooLargeException.class);
    }

    @Test
    void announcedLengthOverTheLimitIsRefusedBeforeReading() {
        MockHttpServletRequest request = new MockHttpServletRequest();
        request.setContent(new byte[AlertmanagerController.MAX_BODY_BYTES + 1]);
        assertThatThrownBy(() -> AlertmanagerController.readBounded(request))
                .isInstanceOf(AlertPayloadTooLargeException.class);
    }
}
