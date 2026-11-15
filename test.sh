#!/usr/bin/env bash
# test.sh — Legt in einem kind-Cluster ein paar realitätsnahe Test-CRDs
# (nach dem Vorbild von Istio, ArgoCD und cert-manager) inkl. Instanzen an,
# damit main.py etwas zum Auswerten hat. Alle CRDs liegen in eigenen Gruppen
# unter *.crds-test.example.io, alle Instanzen in eigenen Namespaces
# crds-test-*. So kollidiert nichts mit echten CRDs oder Namespaces, und
# cleanup löscht nur, was dieses Skript angelegt hat.
#
# Enthält bewusst:
#   - deprecated API-Versionen (spec.versions[].deprecated + deprecationWarning)
#   - eine CRD ganz ohne Instanzen (Kandidat für --unused)
#   - eine CRD mit veralteter status.storedVersions-Version (Storage-Migration)
#   - eine cluster-scoped CRD
#   - zwei CRDs mit Namenskonflikt (gleiches Kind, gleiche Gruppe), damit die
#     zweite mit status.conditions[NamesAccepted]=False hängen bleibt
#     (Abschnitt "Unhealthy CRDs (status conditions)")
#
# Nur mit --with-broken-webhook zusätzlich:
#   - eine CRD mit Webhook-Konversionsstrategie ohne caBundle und ohne
#     erreichbaren Webhook-Service (CONVERSION-Spalte + Abschnitt
#     "Webhook conversion targets"). GEFÄHRDET DEN CLUSTER: der API-Server
#     versucht bei jeder Abfrage der nicht-Storage-Version über den Watch-
#     Cache-Reflector zu konvertieren und hängt am nicht erreichbaren Ziel —
#     das kann per API Priority & Fairness zu clusterweitem 429-Throttling
#     führen, auch in völlig unbeteiligten Namespaces.
#
# Schutz vor falschem Cluster: Das Skript läuft nur gegen Kontexte, deren Name
# mit "kind-" beginnt. Für andere Kontexte bricht es ab, außer es wird
# ausdrücklich --i-know-this-is-not-kind übergeben. Die Kubeconfig wird nicht
# verändert: jeder kubectl-Aufruf bekommt --context mitgegeben.
#
# Usage:
#   ./test.sh [<context>]                         # CRDs + Instanzen anlegen (ohne <context>: aktueller kubectl-Context)
#   ./test.sh --with-broken-webhook [<context>]   # zusätzlich das riskante Webhook-Szenario anlegen
#   ./test.sh cleanup [<context>]                 # alles wieder entfernen
#   ./test.sh --i-know-this-is-not-kind ...       # Kontext-Prüfung abschalten (nicht empfohlen)

set -euo pipefail

TEST_CRDS=(
    virtualservices.istio.crds-test.example.io
    destinationrules.istio.crds-test.example.io
    applications.argocd.crds-test.example.io
    appprojects.argocd.crds-test.example.io
    certificates.certmanager.crds-test.example.io
    clusterissuers.certmanager.crds-test.example.io
    backends.routing.crds-test.example.io
    endpointsets.routing.crds-test.example.io
)
TEST_NAMESPACES=(crds-test-istio crds-test-argocd crds-test-certmanager)

INCLUDE_BROKEN_WEBHOOK=0
ALLOW_NON_KIND=0
ACTION="apply"
CONTEXT=""
for arg in "$@"; do
    case "$arg" in
        --with-broken-webhook)     INCLUDE_BROKEN_WEBHOOK=1 ;;
        --i-know-this-is-not-kind) ALLOW_NON_KIND=1 ;;
        cleanup)                   ACTION="cleanup" ;;
        -*)
            echo "Unbekannte Option: $arg" >&2
            exit 2
            ;;
        *)
            if [[ -n "$CONTEXT" ]]; then
                echo "Mehr als ein Kontext angegeben: '$CONTEXT' und '$arg'" >&2
                exit 2
            fi
            CONTEXT="$arg"
            ;;
    esac
done

if [[ -z "$CONTEXT" ]]; then
    if ! CONTEXT="$(kubectl config current-context 2>/dev/null)" || [[ -z "$CONTEXT" ]]; then
        echo "Kein aktueller kubectl-Kontext gesetzt. Kontext als Argument angeben." >&2
        exit 1
    fi
fi

if ! kubectl config get-contexts -o name | grep -qxF -- "$CONTEXT"; then
    echo "Kontext '$CONTEXT' existiert nicht in der Kubeconfig." >&2
    exit 1
fi

if [[ "$CONTEXT" != kind-* ]]; then
    if [[ "$ALLOW_NON_KIND" -ne 1 ]]; then
        echo "Abbruch: Kontext '$CONTEXT' ist kein kind-Cluster (Name beginnt nicht mit 'kind-')." >&2
        echo "Dieses Skript legt Test-CRDs an und löscht sie wieder. Nur gegen Wegwerf-Cluster verwenden." >&2
        echo "Wer das trotzdem will, übergibt zusätzlich --i-know-this-is-not-kind." >&2
        exit 1
    fi
    echo "WARNUNG: Kontext '$CONTEXT' ist kein kind-Cluster, Prüfung per --i-know-this-is-not-kind abgeschaltet." >&2
fi

# Alle kubectl-Aufrufe laufen über k(), damit der Kontext fest mitgegeben wird
# und die Kubeconfig unverändert bleibt.
k() {
    kubectl --context "$CONTEXT" "$@"
}

echo "==> Kontext: $CONTEXT"

if [[ "$ACTION" == "cleanup" ]]; then
    echo "==> Räume Test-CRDs und Namespaces auf"
    k delete crd "${TEST_CRDS[@]}" --ignore-not-found
    k delete ns "${TEST_NAMESPACES[@]}" --ignore-not-found
    echo "==> Fertig."
    exit 0
fi

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

echo "==> Namespaces anlegen"
for ns in "${TEST_NAMESPACES[@]}"; do
    k create ns "$ns" --dry-run=client -o yaml | k apply -f - >/dev/null
done

wait_established() {
    local crd="$1"
    k wait --for=condition=Established "crd/${crd}" --timeout=30s >/dev/null
}

# ---------------------------------------------------------------------------
# Istio: VirtualService — deprecated v1alpha3 + storage v1beta1
#
# legacy-routing wird über v1alpha3 angelegt, landet aber wie alle Objekte in
# der Storage-Version v1beta1. main.py zählt nur über die Storage-Version:
# erwartet sind in der v1beta1-Zeile default=2 und crds-test-istio=1, in der
# v1alpha3-Zeile "-". Dass legacy-routing über v1alpha3 geschrieben wurde,
# ist aus einem List-Aufruf nicht ablesbar.
# ---------------------------------------------------------------------------
echo "==> CRD: virtualservices.istio.crds-test.example.io (deprecated v1alpha3 + v1beta1)"
cat > "$WORKDIR/vs-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: virtualservices.istio.crds-test.example.io
spec:
  group: istio.crds-test.example.io
  scope: Namespaced
  names:
    kind: VirtualService
    plural: virtualservices
    singular: virtualservice
  versions:
    - name: v1alpha3
      served: true
      storage: false
      deprecated: true
      deprecationWarning: "istio.crds-test.example.io/v1alpha3 VirtualService is deprecated; use istio.crds-test.example.io/v1beta1"
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
    - name: v1beta1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/vs-crd.yaml"
wait_established virtualservices.istio.crds-test.example.io

k apply -f - <<'EOF'
apiVersion: istio.crds-test.example.io/v1alpha3
kind: VirtualService
metadata:
  name: legacy-routing
  namespace: default
spec: {}
EOF

k apply -f - <<'EOF'
apiVersion: istio.crds-test.example.io/v1beta1
kind: VirtualService
metadata:
  name: reviews-route
  namespace: crds-test-istio
spec: {}
---
apiVersion: istio.crds-test.example.io/v1beta1
kind: VirtualService
metadata:
  name: frontend-route
  namespace: default
spec: {}
EOF

# ---------------------------------------------------------------------------
# Istio: DestinationRule — CRD ohne Instanzen (Kandidat für --unused)
# ---------------------------------------------------------------------------
echo "==> CRD: destinationrules.istio.crds-test.example.io (bewusst ohne Instanzen)"
cat > "$WORKDIR/dr-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: destinationrules.istio.crds-test.example.io
spec:
  group: istio.crds-test.example.io
  scope: Namespaced
  names:
    kind: DestinationRule
    plural: destinationrules
    singular: destinationrule
  versions:
    - name: v1alpha3
      served: true
      storage: false
      deprecated: true
      deprecationWarning: "istio.crds-test.example.io/v1alpha3 DestinationRule is deprecated; use istio.crds-test.example.io/v1beta1"
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
    - name: v1beta1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/dr-crd.yaml"
wait_established destinationrules.istio.crds-test.example.io

# ---------------------------------------------------------------------------
# ArgoCD: Application + AppProject — je eine Version, keine Deprecation
# ---------------------------------------------------------------------------
echo "==> CRD: applications.argocd.crds-test.example.io"
cat > "$WORKDIR/app-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: applications.argocd.crds-test.example.io
spec:
  group: argocd.crds-test.example.io
  scope: Namespaced
  names:
    kind: Application
    plural: applications
    singular: application
  versions:
    - name: v1alpha1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/app-crd.yaml"
wait_established applications.argocd.crds-test.example.io

k apply -f - <<'EOF'
apiVersion: argocd.crds-test.example.io/v1alpha1
kind: Application
metadata:
  name: guestbook
  namespace: crds-test-argocd
spec: {}
---
apiVersion: argocd.crds-test.example.io/v1alpha1
kind: Application
metadata:
  name: payments-service
  namespace: crds-test-argocd
spec: {}
---
apiVersion: argocd.crds-test.example.io/v1alpha1
kind: Application
metadata:
  name: frontend
  namespace: crds-test-argocd
spec: {}
EOF

echo "==> CRD: appprojects.argocd.crds-test.example.io"
cat > "$WORKDIR/appproject-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: appprojects.argocd.crds-test.example.io
spec:
  group: argocd.crds-test.example.io
  scope: Namespaced
  names:
    kind: AppProject
    plural: appprojects
    singular: appproject
  versions:
    - name: v1alpha1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/appproject-crd.yaml"
wait_established appprojects.argocd.crds-test.example.io

k apply -f - <<'EOF'
apiVersion: argocd.crds-test.example.io/v1alpha1
kind: AppProject
metadata:
  name: default
  namespace: crds-test-argocd
spec: {}
EOF

# ---------------------------------------------------------------------------
# cert-manager: Certificate — deprecated v1alpha2 als Storage-Version anlegen,
# Instanzen erzeugen, dann Storage-Version auf v1 umschalten. Danach bleibt
# v1alpha2 in status.storedVersions stehen -> "Storage version migration
# candidate" in main.py.
#
# Nur mit --with-broken-webhook: zusätzlich eine Webhook-Konversionsstrategie
# (ohne caBundle, ohne echten Webhook-Service dahinter) -> "Webhook conversion
# targets" in main.py. Nach dem Storage-Umschalten unten liegen die Objekte
# noch als v1alpha2 in etcd; main.py listet über die neue Storage-Version v1,
# der API-Server muss dafür konvertieren, was mangels erreichbarem Webhook
# fehlschlägt.
# main.py selbst fängt das pro Request ab (siehe _count_instances_by_namespace
# in kubectl.py) — GEFÄHRLICH ist trotzdem der API-Server: der hängt am nicht
# erreichbaren Webhook-Ziel und kann per API Priority & Fairness den gesamten
# Cluster clusterweit drosseln (429 auch in unbeteiligten Namespaces). Deshalb
# nur mit explizitem --with-broken-webhook-Flag und nur gegen Wegwerf-Cluster.
# ---------------------------------------------------------------------------
if [[ "$INCLUDE_BROKEN_WEBHOOK" -eq 1 ]]; then
    echo "==> CRD: certificates.certmanager.crds-test.example.io (Storage-Migrations- + Webhook-Konversions-Szenario)"
    echo "    WARNUNG: enthaelt einen kaputten Conversion-Webhook und kann den API-Server"
    echo "    clusterweit drosseln (429 'Too Many Requests' auch in unbeteiligten Namespaces)."
    CONVERSION_STANZA='  conversion:
    strategy: Webhook
    webhook:
      conversionReviewVersions: ["v1"]
      clientConfig:
        service:
          name: cert-manager-webhook
          namespace: crds-test-certmanager
          path: /convert
          port: 443'
else
    echo "==> CRD: certificates.certmanager.crds-test.example.io (nur Storage-Migrations-Szenario; Webhook-Konversion"
    echo "    übersprungen — mit --with-broken-webhook aktivierbar, siehe Kopfkommentar)"
    CONVERSION_STANZA=""
fi
cat > "$WORKDIR/cert-crd.yaml" <<EOF
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: certificates.certmanager.crds-test.example.io
spec:
  group: certmanager.crds-test.example.io
  scope: Namespaced
  names:
    kind: Certificate
    plural: certificates
    singular: certificate
$CONVERSION_STANZA
  versions:
    - name: v1alpha2
      served: true
      storage: true
      deprecated: true
      deprecationWarning: "certmanager.crds-test.example.io/v1alpha2 Certificate is deprecated; use certmanager.crds-test.example.io/v1"
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
    - name: v1
      served: true
      storage: false
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/cert-crd.yaml"
wait_established certificates.certmanager.crds-test.example.io

k apply -f - <<'EOF'
apiVersion: certmanager.crds-test.example.io/v1alpha2
kind: Certificate
metadata:
  name: web-tls
  namespace: crds-test-certmanager
spec: {}
---
apiVersion: certmanager.crds-test.example.io/v1alpha2
kind: Certificate
metadata:
  name: api-tls
  namespace: crds-test-certmanager
spec: {}
EOF

echo "==> Schalte Storage-Version von v1alpha2 auf v1 um (erzeugt Migrations-Kandidat)"
k patch crd certificates.certmanager.crds-test.example.io --type=json -p='[
  {"op": "replace", "path": "/spec/versions/0/storage", "value": false},
  {"op": "replace", "path": "/spec/versions/1/storage", "value": true}
]'

# ---------------------------------------------------------------------------
# cert-manager: ClusterIssuer — cluster-scoped CRD, keine Deprecation
# ---------------------------------------------------------------------------
echo "==> CRD: clusterissuers.certmanager.crds-test.example.io (cluster-scoped)"
cat > "$WORKDIR/clusterissuer-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: clusterissuers.certmanager.crds-test.example.io
spec:
  group: certmanager.crds-test.example.io
  scope: Cluster
  names:
    kind: ClusterIssuer
    plural: clusterissuers
    singular: clusterissuer
  versions:
    - name: v1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/clusterissuer-crd.yaml"
wait_established clusterissuers.certmanager.crds-test.example.io

k apply -f - <<'EOF'
apiVersion: certmanager.crds-test.example.io/v1
kind: ClusterIssuer
metadata:
  name: letsencrypt-prod
spec: {}
EOF

# ---------------------------------------------------------------------------
# Namenskonflikt: zwei CRDs in derselben Gruppe mit demselben Kind. Die zweite
# bleibt mit status.conditions[NamesAccepted]=False (und dadurch auch nie
# Established) hängen -> "Unhealthy CRDs (status conditions)" in main.py.
# ---------------------------------------------------------------------------
echo "==> CRD: backends.routing.crds-test.example.io (Kind: Backend)"
cat > "$WORKDIR/backend-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: backends.routing.crds-test.example.io
spec:
  group: routing.crds-test.example.io
  scope: Namespaced
  names:
    kind: Backend
    plural: backends
    singular: backend
  versions:
    - name: v1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/backend-crd.yaml"
wait_established backends.routing.crds-test.example.io

echo "==> CRD: endpointsets.routing.crds-test.example.io (Kind: Backend — bewusster Namenskonflikt mit backends.routing.crds-test.example.io)"
cat > "$WORKDIR/endpointsets-crd.yaml" <<'EOF'
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: endpointsets.routing.crds-test.example.io
spec:
  group: routing.crds-test.example.io
  scope: Namespaced
  names:
    kind: Backend
    plural: endpointsets
    singular: endpointset
  versions:
    - name: v1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
EOF
k apply -f "$WORKDIR/endpointsets-crd.yaml"
echo "    (wird absichtlich NIE Established — NamesAccepted=False wegen Kind-Konflikt)"
k wait --for=condition=Established "crd/endpointsets.routing.crds-test.example.io" --timeout=15s \
    || echo "    -> wie erwartet nicht Established."

echo
echo "==> Fertig. Angelegte CRDs:"
k get crd "${TEST_CRDS[@]}"

echo
CURRENT_CONTEXT="$(kubectl config current-context 2>/dev/null || true)"
echo "Jetzt testen mit:"
if [[ "$CURRENT_CONTEXT" != "$CONTEXT" ]]; then
    echo "  (main.py nutzt den aktuellen Kubeconfig-Kontext '${CURRENT_CONTEXT:-<keiner>}', nicht '$CONTEXT'."
    echo "   Vorher z. B. 'kubectl config use-context $CONTEXT' ausführen.)"
fi
echo "  uv run python main.py -g crds-test.example.io"
echo "  uv run python main.py -g crds-test.example.io --unused   # sollte destinationrules.istio.crds-test.example.io zeigen"
echo
echo "In der Ausgabe von 'uv run python main.py' zusätzlich zu beachten:"
echo "  - INSTANCES nur in der Storage-Zeile: virtualservices.istio.crds-test.example.io"
echo "    v1beta1 mit default=2 und crds-test-istio=1, v1alpha3 zeigt '-'"
if [[ "$INCLUDE_BROKEN_WEBHOOK" -eq 1 ]]; then
    echo "  - Abschnitt 'Webhook conversion targets': certificates.certmanager.crds-test.example.io"
    echo "    mit Ziel cert-manager-webhook.crds-test-certmanager:443/convert und Hinweis"
    echo "    auf fehlendes caBundle (ACHTUNG: kann den API-Server clusterweit drosseln)"
fi
echo "  - Abschnitt 'Unhealthy CRDs (status conditions)':"
echo "    endpointsets.routing.crds-test.example.io mit NamesAccepted=False"
echo
echo "Aufräumen mit:"
echo "  ./test.sh cleanup $CONTEXT"
