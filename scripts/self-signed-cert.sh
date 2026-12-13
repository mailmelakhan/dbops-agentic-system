#!/usr/bin/env bash
# Step 2 of the first deploy (deployment design §5.4): Cognito sign-in on the load balancer needs HTTPS, and ACM
# won't issue a certificate for *.elb.amazonaws.com. This makes a self-signed certificate for the load balancer's
# DNS name (the LoadBalancerDnsName output of DbOpsApp), imports it into ACM in the current AWS region (the
# load balancer's region: set AWS_REGION or --region via AWS_DEFAULT_REGION) and prints its ARN.
# Browsers warn about the certificate until the domain exists; then delete it (aws acm delete-certificate).
#   scripts/self-signed-cert.sh dbops-1234567890.eu-west-1.elb.amazonaws.com
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <load-balancer-dns-name>" >&2
  exit 2
fi
name="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
if ! [[ "$name" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$ ]] || [ "${#name}" -gt 253 ]; then
  echo "not a DNS name: $1 (give the bare name, without https:// or a path)" >&2
  exit 2
fi

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT  # the private key never outlives the import

# 397 days: the longest validity browsers accept for a leaf certificate.
if ! openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 397 \
  -keyout "$workdir/key.pem" -out "$workdir/cert.pem" \
  -subj "/CN=$name" \
  -addext "subjectAltName=DNS:$name" 2>"$workdir/openssl.log"; then
  cat "$workdir/openssl.log" >&2
  echo "openssl failed (it needs OpenSSL 1.1.1+ or LibreSSL 3.1+ for -addext)" >&2
  exit 1
fi

arn="$(aws acm import-certificate \
  --certificate "fileb://$workdir/cert.pem" \
  --private-key "fileb://$workdir/key.pem" \
  --tags Key=Name,Value=dbops-self-signed \
  --query CertificateArn --output text)"

echo "$arn"  # stdout is the ARN alone, so arn="$(scripts/self-signed-cert.sh <name>)" works
{
  echo
  echo "Imported. Deploy DbOpsApp with:"
  echo "  -c certificateArn=$arn -c lbDnsName=$name"
} >&2
