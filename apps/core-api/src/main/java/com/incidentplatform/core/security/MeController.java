package com.incidentplatform.core.security;

import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

/** Who the API token belongs to. Every authenticated role may call it (see SecurityConfig). */
@RestController
public class MeController {

    public record Me(String username, ApiRole role) {
    }

    @GetMapping("/api/v1/me")
    public Me me(@AuthenticationPrincipal ApiPrincipal principal) {
        return new Me(principal.username(), principal.role());
    }
}
