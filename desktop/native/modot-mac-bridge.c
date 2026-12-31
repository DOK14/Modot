/*
 * Ultra-thin pure-C Node-API v8 bridge hosted directly inside Modot.app (Electron main process).
 * Delegates all macOS ScreenCaptureKit (SCStream), AXUIElement, CGEvent, and Vision OCR calls
 * to libmodot_mac_desktop.dylib inside the same Modot.app PID so macOS TCC responsible-process
 * attribution always matches Modot.app (zero detached-CLI -3801 denials).
 */
#define NAPI_VERSION 8
#ifdef MODOT_HAS_NODE_API_H
#include <node_api.h>
#else
#include "modot-napi-minimal.h"
#endif

#include <stdlib.h>
#include <string.h>

typedef void (*modot_mac_reply_cb_t)(void* ctx, const char* resp_json);

extern void modot_mac_desktop_init(void);
extern void modot_mac_desktop_call_async(const char* req_json, void* ctx, modot_mac_reply_cb_t cb);
extern void modot_mac_desktop_shutdown(void);

typedef struct {
  napi_deferred deferred;
  napi_threadsafe_function tsfn;
  int settled;
} CallContext;

static void on_tsfn_finalize(napi_env env, void* finalize_data, void* finalize_hint) {
  (void)env;
  (void)finalize_hint;
  CallContext* ctx = (CallContext*)finalize_data;
  if (ctx) {
    free(ctx);
  }
}

static void on_reply_js(napi_env env, napi_value js_cb, void* context, void* data) {
  (void)js_cb;
  CallContext* ctx = (CallContext*)context;
  char* resp = (char*)data;
  if (env != NULL && ctx != NULL && !ctx->settled) {
    ctx->settled = 1;
    const char* text = resp ? resp : "{\"ok\":false,\"errorCode\":\"native_empty\",\"error\":\"原生桥未返回结果\"}";
    napi_value js_str = NULL;
    if (napi_create_string_utf8(env, text, NAPI_AUTO_LENGTH, &js_str) == napi_ok && js_str != NULL) {
      napi_resolve_deferred(env, ctx->deferred, js_str);
    } else {
      napi_value msg = NULL;
      napi_value err = NULL;
      napi_create_string_utf8(env, "Failed to decode native response", NAPI_AUTO_LENGTH, &msg);
      napi_create_error(env, NULL, msg, &err);
      napi_reject_deferred(env, ctx->deferred, err);
    }
  }
  if (resp) {
    free(resp);
  }
}

static void on_reply_native(void* raw_ctx, const char* resp_json) {
  CallContext* ctx = (CallContext*)raw_ctx;
  if (!ctx) return;
  char* copy = NULL;
  if (resp_json) {
    size_t len = strlen(resp_json);
    copy = (char*)malloc(len + 1);
    if (copy) {
      memcpy(copy, resp_json, len + 1);
    }
  }
  if (napi_call_threadsafe_function(ctx->tsfn, copy, napi_tsfn_blocking) != napi_ok) {
    if (copy) free(copy);
  }
  napi_release_threadsafe_function(ctx->tsfn, napi_tsfn_release);
}

static napi_value js_call(napi_env env, napi_callback_info info) {
  size_t argc = 1;
  napi_value argv[1];
  if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) {
    napi_throw_error(env, "EINVAL", "call(reqJson) requires a JSON string argument");
    return NULL;
  }

  size_t str_len = 0;
  if (napi_get_value_string_utf8(env, argv[0], NULL, 0, &str_len) != napi_ok) {
    napi_throw_error(env, "EINVAL", "reqJson must be a string");
    return NULL;
  }

  char* req_buf = (char*)malloc(str_len + 1);
  if (!req_buf) {
    napi_throw_error(env, "ENOMEM", "Out of memory allocating request buffer");
    return NULL;
  }
  size_t copied = 0;
  if (napi_get_value_string_utf8(env, argv[0], req_buf, str_len + 1, &copied) != napi_ok) {
    free(req_buf);
    napi_throw_error(env, "EINVAL", "Failed to read reqJson string");
    return NULL;
  }
  req_buf[copied] = '\0';

  CallContext* ctx = (CallContext*)calloc(1, sizeof(CallContext));
  if (!ctx) {
    free(req_buf);
    napi_throw_error(env, "ENOMEM", "Out of memory allocating CallContext");
    return NULL;
  }

  napi_value promise = NULL;
  if (napi_create_promise(env, &ctx->deferred, &promise) != napi_ok) {
    free(req_buf);
    free(ctx);
    napi_throw_error(env, "EINTERNAL", "Failed to create Promise");
    return NULL;
  }

  napi_value resource_name = NULL;
  napi_create_string_utf8(env, "modot_mac_desktop_call", NAPI_AUTO_LENGTH, &resource_name);

  if (napi_create_threadsafe_function(
        env,
        NULL,
        NULL,
        resource_name,
        1,
        1,
        ctx,
        on_tsfn_finalize,
        ctx,
        on_reply_js,
        &ctx->tsfn) != napi_ok) {
    free(req_buf);
    free(ctx);
    napi_throw_error(env, "EINTERNAL", "Failed to create threadsafe function");
    return NULL;
  }

  modot_mac_desktop_call_async(req_buf, ctx, on_reply_native);
  free(req_buf);
  return promise;
}

static napi_value js_shutdown(napi_env env, napi_callback_info info) {
  (void)info;
  modot_mac_desktop_shutdown();
  napi_value ok = NULL;
  napi_get_boolean(env, true, &ok);
  return ok;
}

__attribute__((visibility("default")))
napi_value napi_register_module_v1(napi_env env, napi_value exports) {
  modot_mac_desktop_init();
  napi_property_descriptor props[] = {
    { "call", NULL, js_call, NULL, NULL, NULL, napi_default, NULL },
    { "shutdown", NULL, js_shutdown, NULL, NULL, NULL, napi_default, NULL },
  };
  napi_define_properties(env, exports, 2, props);
  return exports;
}
