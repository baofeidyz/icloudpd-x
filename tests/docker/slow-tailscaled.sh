#!/bin/sh
# Never create the socket. The local UI must start during the readiness wait.
echo "TEST tailscaled waiting"
exec sleep 120
