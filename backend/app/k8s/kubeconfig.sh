# 위 내용을 wharfline-rbac.yaml로 저장한 뒤, 클러스터 관리자 권한이 있는 컴퓨터에서 실행하세요.
NS=shop
kubectl apply -f wharfline-rbac.yaml
SERVER=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl -n $NS get secret wharfline-token -o jsonpath='{.data.ca\.crt}')
TOKEN=$(kubectl -n $NS get secret wharfline-token -o jsonpath='{.data.token}' | base64 -d)
cat > wharfline-kubeconfig.yaml <<EOF
apiVersion: v1
kind: Config
current-context: wharfline
clusters: [{ name: c, cluster: { server: "$SERVER", certificate-authority-data: "$CA" } }]
users: [{ name: wharfline, user: { token: "$TOKEN" } }]
contexts: [{ name: wharfline, context: { cluster: c, user: wharfline, namespace: $NS } }]
EOF
# wharfline-kubeconfig.yaml 내용을 Wharfline에 붙여 넣고, 파일은 지우세요.
