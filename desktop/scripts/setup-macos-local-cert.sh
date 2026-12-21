#!/usr/bin/env bash
# 为本机 Modot.app 源码构建创建一次性固定自签名代码签名证书（"Modot Local Dev Signing"）。
# 只需运行一次：之后每次执行 Build-Modot.command 都会自动复用同一证书签名并固定安装到 ~/Applications/Modot.app，
# 避免 ad-hoc cdhash 每次变化导致 macOS 辅助功能 / 屏幕录制权限失效。
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "仅支持在 macOS 上运行此脚本。" >&2
  exit 1
fi

CERT_NAME="${1:-Modot Local Dev Signing}"
KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"

# 已存在有效且受信任的同名代码签名证书时直接退出（幂等）
if /usr/bin/security find-identity -v -p codesigning "$KEYCHAIN" 2>/dev/null | grep -Fq "\"$CERT_NAME\""; then
  echo "已检测到本机固定代码签名证书：$CERT_NAME"
  /usr/bin/security find-identity -v -p codesigning "$KEYCHAIN" | grep -F "\"$CERT_NAME\""
  echo "无需重复创建。后续运行 bash ./Build-Modot.command 将自动使用此证书并固定安装到 ~/Applications/Modot.app。"
  exit 0
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/modot-local-cert.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
chmod 700 "$TMP_DIR"

CONF="$TMP_DIR/cert.cnf"
KEY="$TMP_DIR/key.pem"
CERT="$TMP_DIR/cert.pem"
P12="$TMP_DIR/cert.p12"
PASS="$(/usr/bin/openssl rand -hex 16)"

cat > "$CONF" <<EOF
[req]
distinguished_name = req_dn
x509_extensions = v3_codesign
prompt = no

[req_dn]
CN = $CERT_NAME

[v3_codesign]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
subjectKeyIdentifier = hash
EOF

echo "1/3 正在生成 10 年期本机代码签名证书（$CERT_NAME）…"
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout "$KEY" -out "$CERT" -days 3650 \
  -config "$CONF" >/dev/null 2>&1

/usr/bin/openssl pkcs12 -export \
  -inkey "$KEY" -in "$CERT" -out "$P12" \
  -passout "pass:$PASS" >/dev/null 2>&1

echo "2/3 正在导入到当前用户的登录钥匙串（仅允许 codesign 使用）…"
/usr/bin/security import "$P12" -k "$KEYCHAIN" -P "$PASS" -T /usr/bin/codesign >/dev/null

echo "3/3 正在为代码签名设置本机信任（macOS 会弹出一次密码或触控 ID 确认）…"
/usr/bin/security add-trusted-cert -r trustRoot -p codeSign -k "$KEYCHAIN" "$CERT"

echo "正在核对证书状态…"
if /usr/bin/security find-identity -v -p codesigning "$KEYCHAIN" | grep -Fq "\"$CERT_NAME\""; then
  /usr/bin/security find-identity -v -p codesigning "$KEYCHAIN" | grep -F "\"$CERT_NAME\""
  echo "完成！现在运行 bash ./Build-Modot.command 将自动使用该固定证书，并保留系统「辅助功能」与「屏幕录制」授权。"
else
  echo "证书已导入但尚未标记为受信任。请打开「钥匙串访问」→「登录」找到 \"$CERT_NAME\"，将「代码签名」设为「始终信任」。" >&2
  exit 1
fi
