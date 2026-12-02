package com.mars.auris.common.utils;

import java.util.UUID;

/**
 * @author geyan
 * @date 2026/12/2
 */
public final class UTools {


    private UTools() {}

    public static String randomUUID() {
        return UUID.randomUUID().toString().replace("-", "");
    }
}
