import { useId, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, ApiError, errMsg, parseEnv } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { useRollbackRule } from "../lib/ops";
import { indentOnTab } from "../lib/indent";
import type { BuildRepo, BundleFile, EnvSet, Group, Inventory, Job, Key, Member, Repo, UpMode } from "../lib/types";
import { EnvSource, type EnvMode } from "../components/EnvSource";
import { useEditEnv } from "./EnvPatchModal";
import { GroupSelect } from "../components/GroupSelect";
import { Icon } from "../components/Icon";
import { ModalBody, ModalFoot, ModalHead, YesNoModal } from "../components/Modal";
import { PickDeploy, UpModeField, useDownChoices, usesCompose } from "../components/ComposeServices";
import { DEFAULT_WATCH, VerifyField, WatchField, verifyBody, verifyDraft, verifyError, watchError } from "../components/VerifyField";
import { GuideContext, JOB_STEPS, TipSpot, type JobStepId, type TipId } from "./JobGuide";
import { copyText, NewHostModal, NewInventoryModal, NewKeyModal, NewRegistryModal } from "./ResourceModals";
import { RunUserField } from "./AgentModals";
import { COMPOSE_NAMES, ComposePreview, isComposeName } from "../components/ComposePreview";
import { RepoAutofill, type RepoDraft } from "../components/RepoAutofill";
import { GroupModal } from "./AccessModals";
import { FileWorkspaceModal, NEW_FILE, riskyIn, useBundleUpload, type FileUpdate } from "./FileWorkspace";
import { PlaybookEditor } from "../pages/PlaybookEditor";
import { KubeJobEditor } from "../pages/KubeJob";
import { Banner, Button, Check, Chip, Field, Hint, Input, Loading, PageHeader, Select, Seg, Switch, Textarea, cx } from "../components/ui";

/* Same rules as the server (docs/deploy-simplify.md). */
const PATH_RE = /^(?!\/)(?!.*\.\.)[A-Za-z0-9_./-]+\.ya?ml$/;
const IMAGE_RE = /^[a-z0-9.-]+(:\d+)?(\/[a-z0-9._-]+)+$/;
const TAG_RE = /^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const NO_KEY = "";

/** parse_image from the design doc: "postgres:15" -> docker.io/library/postgres + 15. */
function parseImage(text: string): { ref: string; tag: string } | { error: string } {
  const t = text.trim().replace(/^https:\/\//, "");
  if (t.includes("@")) return { error: "digest(@sha256:…)는 쓸 수 없어요. 태그로 적어 주세요." };
  const slash = t.lastIndexOf("/");
  const colon = t.indexOf(":", slash + 1);
  let ref = (colon >= 0 ? t.slice(0, colon) : t).toLowerCase();
  const tag = colon >= 0 ? t.slice(colon + 1) : "latest";
  const parts = ref.split("/");
  if (!/[.:]/.test(parts[0]) && parts[0] !== "localhost") ref = parts.length === 1 ? `docker.io/library/${ref}` : `docker.io/${ref}`;
  if (!IMAGE_RE.test(ref)) return { error: "이미지 이름을 확인해 주세요. 예: postgres:15, ghcr.io/acme/api:v1.2" };
  if (!TAG_RE.test(tag)) return { error: "태그는 영문, 숫자, 점(.), 밑줄(_), 하이픈(-)으로 적어 주세요." };
  return { ref, tag };
}

const isSsh = (url: string) => /^(git@|ssh:\/\/)/.test(url.trim());

type Mode = "new" | "edit" | "copy";
type Source = "git" | "builtin" | "script" | "compose";
/** Where a Compose app's file comes from. */
type ComposeFrom = "git" | "text";
const COMPOSE_FILE = "docker-compose.yml";

/** A starting name for a Compose app: the repo's name, or the `name:` in the file. */
function composeName(from: ComposeFrom, url: string, content: string): string {
  if (from === "git") return url.trim().replace(/\.git$/, "").split(/[/:]/).pop() ?? "";
  return content.match(/^name:\s*["']?([\w.-]+)/m)?.[1] ?? "";
}
interface StepDraft {
  id: number;
  name: string;
  run: string;
}
let stepSeq = 0;
interface ExtraDraft {
  id: number;
  image: string;
  var: string;
  /** The variable name follows the image name until it is typed in. */
  auto?: boolean;
}
/** A build repo row: which of the job's images the repo builds. */
interface BuildRepoDraft {
  id: number;
  url: string;
  branch: string;
  images: string[];
  on: BuildRepo["on"];
  check: boolean;
}
/** An image of the job. `version`: the variable its version comes from ("" = the main image); null when the file writes the tag. */
interface ImageChoice {
  ref: string;
  version: string | null;
}
const VAR_RE = /^[A-Z][A-Z0-9_]{0,23}$/;
/** Variables Wharfline sets itself, and common shell variables, never asked for in the env step. */
const BUILTIN_VARS = ["SERVICE_PATH", "ENV_FILE", "IMAGE", "IMAGE_TAG", "IMAGE_REF", "ROLLOUT_SERVICES"];
const SHELL_VARS = new Set(["HOME", "PATH", "USER", "PWD", "OLDPWD", "SHELL", "HOSTNAME", "LANG", "TERM", "UID", "PPID", "RANDOM", "IFS"]);

/** "ghcr.io/acme/api-server:v1" -> "API_SERVER": a starting variable name for an extra image. */
function varFromImage(text: string): string {
  const name = text.trim().split("/").pop()?.split(":")[0] ?? "";
  const v = name.toUpperCase().replace(/[^A-Z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  return /^[A-Z]/.test(v) ? v.slice(0, 24) : "";
}

/** $NAME and ${NAME} in scripts and files (upper case, the env-variable convention). */
function usedVars(texts: string[]): string[] {
  const out = new Set<string>();
  for (const t of texts) for (const m of t.matchAll(/\$\{?([A-Z_][A-Z0-9_]*)/g)) out.add(m[1]);
  return [...out];
}

/** Variables every use of which has a default (${V:-x} or ${V-x}): fine without a value. */
function defaultedVars(texts: string[]): Set<string> {
  const withDefault = new Set<string>();
  const without = new Set<string>();
  for (const t of texts)
    for (const m of t.matchAll(/\$(\{)?([A-Z_][A-Z0-9_]*)(:?-)?/g)) (m[1] && m[3] ? withDefault : without).add(m[2]);
  return new Set([...withDefault].filter((v) => !without.has(v)));
}

interface FileImage {
  path: string;
  value: string; // as written after image:
  ref: string;
  tag: string | null;
  var: string; // tracking variable name ("" = main image)
  tagVar: string; // the variable the file reads for the tag, as written (${APP_VERSION} -> APP_VERSION)
  fixed: boolean; // a literal tag (or none): not following a variable
}
const escapeRe = (t: string) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** `image: …` values in compose / Kubernetes files. `${NAME_TAG}` -> track NAME; a literal tag -> suggest a variable. */
function findFileImages(files: BundleFile[]): FileImage[] {
  const out: FileImage[] = [];
  const seen = new Set<string>();
  for (const f of files) {
    // Same rules as the server (bundles.file_images): a ${...} may hold spaces, e.g. ${V:?set V in .env}.
    for (const m of (f.content ?? "").matchAll(/^\s*-?\s*image:\s*["']?((?:\$\{[^}\n]*\}|[^\s"'#])+)/gm)) {
      const value = m[1];
      if (seen.has(value) || value.includes("@")) continue;
      seen.add(value);
      const plain = value.replace(/\$\{[^}]*\}/g, (x) => "x".repeat(x.length)); // colons and slashes inside ${...} don't count
      const colon = plain.indexOf(":", plain.lastIndexOf("/") + 1);
      const ref = colon >= 0 ? value.slice(0, colon) : value;
      const tag = colon >= 0 ? value.slice(colon + 1) : null;
      if (ref.includes("${")) continue; // the image name itself comes from a variable
      const v = tag?.match(/^\$\{([A-Z_][A-Z0-9_]*)(?::?[-?][^}]*)?\}$/);
      if (v) out.push({ path: f.path, value, ref, tag: null, var: v[1] === "IMAGE_TAG" ? "" : v[1].replace(/_TAG$/, ""), tagVar: v[1], fixed: false });
      else out.push({ path: f.path, value, ref, tag, var: varFromImage(ref), tagVar: "", fixed: true });
    }
  }
  return out;
}

/** Same as the server's app_slug: "api-server · production" -> "api-server-production". */
function slug(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
}

/** A starting point like the usual CI deploy: pull the new image, recreate, clean up. */
const SCRIPT_EXAMPLE: Omit<StepDraft, "id">[] = [
  { name: "이미지 받기", run: 'mkdir -p "$SERVICE_PATH"\ncd "$SERVICE_PATH"\ndocker compose pull' },
  { name: "컨테이너 교체", run: 'cd "$SERVICE_PATH"\ndocker compose up -d --remove-orphans' },
  { name: "정리", run: "docker image prune -f" },
];

/* 스크립트 가이드: "예시 보기" opens one, to copy from or to fill the script with. */
/** Whether an uploaded file is what an applied example needs: the same path, or for compose any compose file name at any
 * depth, for Kubernetes any YAML manifest. The banner only says the deploy cannot run yet, so near matches count. */
function fileServes(path: string, need: { path: string; guide: GuideId }) {
  const p = path.replace(/^\.\//, "").toLowerCase();
  if (p === need.path.toLowerCase()) return true;
  const base = p.split("/").pop() ?? p;
  if (need.guide === "kubernetes") return /\.ya?ml$/.test(base) && !COMPOSE_NAMES.includes(base);
  return COMPOSE_NAMES.includes(base);
}

interface ScriptGuide {
  title: string;
  summary: string;
  intro: string;
  notes: string[];
  file?: { path: string; content: string };
  steps: Omit<StepDraft, "id">[];
}
type GuideId = "compose" | "rollout" | "kubernetes";
const COMPOSE_SAMPLE = `services:
  app:
    image: ghcr.io/acme/app:\${APP_TAG}
    restart: unless-stopped
    env_file: .env
    ports:
      - "8080:8080"
`;
const ROLLOUT_SAMPLE = `services:
  app:
    image: ghcr.io/acme/app:\${APP_TAG}
    restart: unless-stopped
    env_file: .env
    # rollout은 새 컨테이너를 옆에 띄운 뒤 옛 것을 내려요.
    # 그래서 container_name과 ports를 쓰지 않고, 앞단 프록시가 서비스 이름(app)으로 찾아가게 해요.
    expose:
      - "8080"
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://localhost:8080/health"]
      interval: 5s
      timeout: 3s
      retries: 12
    networks: [proxy]

networks:
  proxy:
    external: true
`;
const K8S_SAMPLE = `apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
spec:
  replicas: 2
  selector:
    matchLabels: { app: app }
  template:
    metadata:
      labels: { app: app }
    spec:
      containers:
        - name: app
          image: ghcr.io/acme/app:\${APP_TAG}
          ports:
            - containerPort: 8080
          readinessProbe:
            httpGet: { path: /health, port: 8080 }
---
apiVersion: v1
kind: Service
metadata:
  name: app
spec:
  selector: { app: app }
  ports:
    - port: 80
      targetPort: 8080
`;
const SCRIPT_GUIDES: Record<GuideId, ScriptGuide> = {
  compose: {
    title: "Docker Compose로 배포",
    summary: "docker-compose.yml을 올리고, 새 이미지를 받아 다시 띄워요.",
    intro: "배포 파일 단계에서 올린 docker-compose.yml이 서버의 배포 폴더에 놓여요. 스크립트는 그 폴더에서 이미지를 받고 컨테이너를 바꿔요.",
    notes: [
      "이미지 태그를 ${APP_TAG}처럼 변수로 적으면 실행할 때 버전을 고를 수 있어요. 설정 단계에서 추적할 이미지를 체크해요.",
      "배포 파일 단계의 환경 변수는 같은 폴더에 .env로 놓여요.",
      "교체하는 몇 초 동안 접속이 끊길 수 있어요. 끊기면 안 되면 docker rollout 예시를 보세요.",
    ],
    file: { path: "docker-compose.yml", content: COMPOSE_SAMPLE },
    steps: SCRIPT_EXAMPLE,
  },
  rollout: {
    title: "docker rollout으로 무중단 교체",
    summary: "새 컨테이너가 준비된 뒤 옛 컨테이너를 내려서 접속이 끊기지 않아요.",
    intro: "docker rollout은 서버 초기화 때 함께 설치돼요. 서비스를 잠깐 2개로 늘려 새 컨테이너가 healthy가 되면 옛 컨테이너를 내려요. 어떤 서비스를 rollout할지는 Wharfline이 compose 파일을 보고 $ROLLOUT_SERVICES에 넣어 줘요.",
    notes: [
      "$ROLLOUT_SERVICES에는 container_name, 고정 호스트 포트(\"8080:80\"), 프로필이 없는 서비스만 들어가요. DB처럼 데이터를 가진 서비스(db, postgres, redis …)도 빠져요. 나머지는 마지막 단계에서 평소처럼 교체돼요.",
      "판단을 바꾸려면 서비스에 labels: { wharfline.rollout: \"true\" } 또는 \"false\"를 붙여요. 어떤 서비스가 무중단으로 바뀌는지는 파일 아래 '컨테이너 보기'에서 볼 수 있어요.",
      "healthcheck를 넣어 두세요. 그래야 새 컨테이너가 준비됐는지 보고 옛 것을 내려요.",
      "앞단 프록시(nginx 등)가 같은 네트워크에서 서비스 이름으로 찾아가게 해 주세요.",
      "처음 배포할 때는 '처음이면 띄우기'가 서비스를 띄우고, 배포 전에 떠 있지 않던 서비스는 무중단 교체를 건너뛰어요. 그다음부터는 rollout이 바꿔요.",
      "서버에 docker rollout이 없으면 새 서버 초기화를 다시 하거나 github.com/wowu/docker-rollout 의 설치 방법을 따르세요.",
    ],
    file: { path: "docker-compose.yml", content: ROLLOUT_SAMPLE },
    steps: [
      { name: "이미지 받기", run: 'mkdir -p "$SERVICE_PATH"\ncd "$SERVICE_PATH"\ndocker compose pull' },
      { name: "처음이면 띄우기", run: 'cd "$SERVICE_PATH"\ndocker compose up -d --no-recreate --remove-orphans' },
      { name: "무중단 교체", run: 'cd "$SERVICE_PATH"\nfor s in $ROLLOUT_SERVICES; do docker rollout "$s"; done' },
      { name: "나머지 교체", run: 'cd "$SERVICE_PATH"\ndocker compose up -d --remove-orphans' },
      { name: "정리", run: "docker image prune -f" },
    ],
  },
  kubernetes: {
    title: "Kubernetes에 적용",
    summary: "yaml 파일을 올리고 kubectl apply로 적용해요.",
    intro: "배포 파일 단계에서 올린 yaml 파일이 서버의 배포 폴더에 놓여요. 스크립트는 이미지 태그를 채워 넣은 뒤 kubectl apply로 클러스터에 적용하고, 새 Pod가 준비될 때까지 기다려요.",
    notes: [
      "배포할 서버에 kubectl과 클러스터 접속 정보(kubeconfig)가 있어야 해요.",
      "kubectl은 ${APP_TAG}를 채우지 않아서 envsubst로 먼저 채워요. envsubst가 없으면 sudo apt install gettext-base로 설치해요.",
      "여러 파일이면 zip으로 올리거나(k8s/01_namespace.yaml …) 파일마다 apply 줄을 더해요.",
      "설정 단계에서 추적할 이미지를 체크하면 실행할 때 버전을 고를 수 있어요.",
    ],
    file: { path: "k8s/app.yaml", content: K8S_SAMPLE },
    steps: [
      { name: "적용", run: 'cd "$SERVICE_PATH"\nenvsubst < k8s/app.yaml | kubectl apply -f -' },
      { name: "준비될 때까지 기다리기", run: "kubectl rollout status deployment/app --timeout=180s" },
    ],
  },
};

/* Playbook variables (Git playbook jobs only). Same rules as the server. */
interface VarDraft {
  id: number;
  name: string;
  value: string;
}
const PLAY_VAR_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const PLAY_VAR_MAX = 50;
const PLAY_VAL_MAX = 4096;
/** Names Wharfline passes to the playbook itself. */
const WHARFLINE_PLAY_VARS = new Set(["image", "image_tag", "image_ref", "env_file", "app_name", "registry_host", "registry_user", "registry_password", "env_src"]);
/** Ansible connection and magic variables a job may not set. */
const ANSIBLE_CONN_RE = /^ansible_(host|port|user|password|pass|ssh_\w*|private_key_file|become\w*|sudo\w*|su\w*|connection|shell_\w*|python_interpreter|remote_\w*|timeout|pipelining)$/;
const ANSIBLE_MAGIC = new Set(["hostvars", "groups", "group_names", "inventory_hostname", "inventory_hostname_short", "play_hosts", "ansible_play_hosts", "environment", "omit"]);
const toDrafts = (vars: [string, string][]): VarDraft[] => vars.map(([n, v]) => ({ id: ++stepSeq, name: n, value: v }));

/** Same rule as the server: an absolute folder, no "..". */
const SERVICE_PATH_RE = /^\/(?!.*(^|\/)\.\.?(\/|$))[A-Za-z0-9._/-]{1,254}$/;
/** Environment choice: "keep" only exists when editing; "on" means EnvSource decides paste or existing. */
type EnvChoice = "keep" | "none" | "on" | "copy"; // copy: 복제 only, a new set with the source job's values

interface GroupsData {
  groups: Group[];
  repos: string[];
}

/** Image text for the form from a job: ref + ":" + defaultTag, or just the ref when the tag is latest. */
function jobImageText(job: Job): string {
  if (!job.image) return "";
  return job.defaultTag && job.defaultTag !== "latest" ? `${job.image}:${job.defaultTag}` : job.image;
}

/** Back to where the editor was opened from, or to `fallback` when it was opened by its URL. */
function useBack(fallback: string) {
  const nav = useNavigate();
  const loc = useLocation();
  return () => (loc.key !== "default" ? nav(-1) : nav(fallback));
}

/** /jobs/new: a new deploy job. ?guide=1 starts with the guide on. */
export function NewJobPage() {
  const [q] = useSearchParams();
  const back = useBack("/jobs");
  return <JobEditor mode="new" onClose={back} initialGuide={q.get("guide") === "1"} />;
}

/** The job of /jobs/:id/…, or what to show instead while it loads or when it is gone. */
function useRouteJob(): { job?: Job; gone: ReactNode } {
  const { id = "" } = useParams();
  const { data, error } = useApi<Job[]>("/jobs");
  const job = data?.find((j) => j.id === id);
  if (error) return { gone: <EditorMissing text={`배포 작업을 불러오지 못했어요: ${errMsg(error)}`} /> };
  if (!data) return { gone: <Loading /> };
  if (!job) return { gone: <EditorMissing text="이 배포 작업을 찾을 수 없어요. 지워졌거나 볼 권한이 없어요." /> };
  return { job, gone: null };
}

function EditorMissing({ text }: { text: string }) {
  return (
    <>
      <EditorBack to="/jobs" label="배포 작업" />
      <div className="bg-surface rounded-xl shadow-soft px-5 py-10 text-center text-muted text-[13px]">{text}</div>
    </>
  );
}

function EditorBack({ to, label }: { to: string; label: ReactNode }) {
  return (
    <Link to={to} className="inline-flex items-center gap-1 text-[13px] text-muted hover:text-fg w-fit -mb-3">
      <Icon name="chev" className="size-3.5 rotate-90" />
      {label}
    </Link>
  );
}

/** /jobs/:id/edit */
export function EditJobPage() {
  const { job, gone } = useRouteJob();
  const back = useBack(job ? `/jobs/${job.id}` : "/jobs");
  if (!job) return <>{gone}</>;
  if (!job.canEdit) return <EditorMissing text="이 배포 작업을 고칠 권한이 없어요." />;
  if (job.kube) return <KubeJobEditor key={job.id} mode="edit" job={job} onClose={back} />;
  if (job.playbook.kind === "upload" || job.playbook.kind === "git") return <PlaybookEditor key={job.id} mode="edit" job={job} onClose={back} />;
  return <JobEditor key={job.id} mode="edit" job={job} onClose={back} initialGuide={false} />;
}

/** /jobs/:id/copy: a new job filled in from the job: same method, files, images, targets and settings; same .env set. */
export function CopyJobPage() {
  const { job, gone } = useRouteJob();
  const back = useBack("/jobs");
  const [files, setFiles] = useState<BundleFile[] | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    if (!job || files !== null) return;
    if (job.playbook.kind !== "script" || !job.files.length) {
      setFiles([]);
      return;
    }
    api.get<BundleFile[]>(`/jobs/${job.id}/files`).then(
      (fs) => setFiles(fs.map((f) => ({ ...f, size: f.size ?? (f.content ?? "").length }))),
      (e) => setErr(errMsg(e)),
    );
  }, [job, files]);
  if (!job) return <>{gone}</>;
  if (job.kube) return <KubeJobEditor mode="copy" job={job} onClose={back} />;
  if (job.playbook.kind === "upload" || job.playbook.kind === "git") return <PlaybookEditor mode="copy" job={job} onClose={back} />;
  if (err) return <EditorMissing text={`파일을 불러오지 못했어요: ${err}`} />;
  if (files === null) return <Loading />;
  return <JobEditor mode="copy" job={{ ...job, files }} onClose={back} initialGuide={false} />;
}

/** Step-by-step deploy job page for creating, copying and editing (docs/deploy-edit.md). */
function JobEditor({ mode, job, onClose, initialGuide }: { mode: Mode; job?: Job; onClose: () => void; initialGuide: boolean }) {
  const { toast, refresh, openModal, withSudo, session, can } = useApp();
  // Deployers: new jobs are protected with auto-deploy off, and those two can't be changed; .env values can't be pasted.
  const fixedSafety = !can("run_protected");
  const canEnv = can("env");
  const canResources = can("resources");
  const nav = useNavigate();
  const editing = mode === "edit" && !!job;
  const copying = mode === "copy" && !!job;
  const inventories = useApi<Inventory[]>("/inventory").data ?? [];
  const allRepos = (useApi<Repo[]>("/repos").data ?? []).filter((r) => r.kind !== "builtin");
  const repos = allRepos.filter((r) => r.kind === "git");
  const keys = useApi<Key[]>("/keys").data ?? [];
  const envs = useApi<EnvSet[]>("/envs").data ?? [];
  const membersRes = useApi<Member[]>("/members");
  const groupsRes = useApi<GroupsData>("/groups");

  const pb = job?.playbook;
  const [name, setName] = useState(copying ? `${job.name} 복사본` : job?.name ?? "");
  const [source, setSource] = useState<Source>(pb?.kind === "builtin" ? "builtin" : job?.compose ? "compose" : pb?.kind === "script" ? "script" : job ? "git" : "script");
  const scriptLike = source === "script" || source === "compose";
  const [composeFrom, setComposeFrom] = useState<ComposeFrom>(job?.compose && !job.composePath ? "text" : "git");
  const [composeBusy, setComposeBusy] = useState(false);
  const [nameTouched, setNameTouched] = useState(!!job);
  const [neededFile, setNeededFile] = useState<{ path: string; guide: GuideId } | null>(null); // an applied example's file, until uploaded
  const isRepo = pb && (pb.kind === "git" || pb.kind === "local");
  const repoCompose = !!job?.compose && !!job.composePath;
  const src = job?.repoSource ?? null; // a file + script job's repo folder
  const [url, setUrl] = useState(isRepo || repoCompose ? pb!.url : src?.url ?? "");
  const [branch, setBranch] = useState(isRepo || repoCompose ? pb!.branch : src?.branch ?? "main");
  const [path, setPath] = useState(isRepo ? pb.path : repoCompose ? job!.composePath! : src?.path ?? "");
  // File + script jobs: take the files from the repo at each deploy; 변경 감지: ask when they changed.
  const [takeFromRepo, setTakeFromRepo] = useState(!!src);
  const [detect, setDetect] = useState(job?.detectChanges ?? false);
  // 이미지마다 버전: one variable read by different images gives each its own version (new jobs; jobs made before: off).
  const [perImage, setPerImage] = useState(job?.tagPerImage ?? true);
  const [steps, setSteps] = useState<StepDraft[]>(() => (job?.script ?? []).map((st) => ({ ...st, id: ++stepSeq })));
  const [servicePath, setServicePath] = useState(job?.servicePath ?? "");
  const [runUser, setRunUser] = useState(job?.runUser ?? "");
  const [files, setFiles] = useState<BundleFile[]>(() => (job?.files ?? []).map((f) => ({ ...f })));
  const [filesTouched, setFilesTouched] = useState(false);
  // Tracked images in one list. The row with an empty variable name is the main image ($IMAGE_TAG).
  const [tracks, setTracks] = useState<ExtraDraft[]>(() => [
    ...(job?.image ? [{ id: ++stepSeq, image: jobImageText(job), var: "" }] : []),
    ...(job?.extraImages ?? []).map((x) => ({
      id: ++stepSeq,
      image: x.defaultTag && x.defaultTag !== "latest" ? `${x.ref}:${x.defaultTag}` : x.ref,
      var: x.var,
    })),
  ]);
  const image = tracks.find((t) => t.var === "")?.image ?? "";
  const extras = tracks.filter((t) => t.var !== "");
  const [key, setKey] = useState(NO_KEY);
  const [inv, setInv] = useState(job?.inventory ?? "");
  const [targets, setTargets] = useState<string[]>(job ? [...job.targets] : []);
  // A copy uses the same .env set (저장된 것 쓰기); pick another one or paste new values in the 환경 변수 step.
  const [envChoice, setEnvChoice] = useState<EnvChoice>(editing ? "keep" : copying && job.env ? "copy" : "none");
  // Writing a .env here makes a new set, or replaces the job's whole set: that takes someone who may see it.
  const canPaste = canEnv || (can("env_write") && !(editing && job?.env));
  const [envMode, setEnvMode] = useState<EnvMode>(canPaste ? "paste" : "existing");
  const [envText, setEnvText] = useState("");
  const [envPick, setEnvPick] = useState(job?.env ?? "");
  // The current set's values, shown in place after the password re-check (edit only).
  // Shown as KEY=VALUE text; saving writes a new version of the set right away, apart from the job.
  const shownEnv = envs.find((x) => x.name === job?.env);
  // The set this job uses, in the .env editor; saving stores a new version for every job using it.
  const editEnv = useEditEnv();
  const showEnv = () => {
    if (!shownEnv) return toast(`${job?.env} 세트를 찾지 못했어요`, "error");
    editEnv(shownEnv, { always: true });
  };
  const [hook, setHook] = useState(job ? job.hook : false);
  const [hookRule, setHookRule] = useState(job?.hookRule ?? "v");
  // 빌드 완료 대기 시간 (seconds); empty: the server's default
  const [delay, setDelay] = useState(job?.autoDelay != null ? String(job.autoDelay) : "");
  // The Git repos that build this job's images. A row saved without an address shows its owner/name.
  const [buildRepos, setBuildRepos] = useState<BuildRepoDraft[]>(() =>
    (job?.buildRepos ?? []).map((r) => ({ id: ++stepSeq, url: r.url || r.repo, branch: r.branch ?? "", images: r.images, on: r.on, check: r.check })),
  );
  const [links, setLinks] = useState<LinkDraft[]>(() => (job?.links ?? []).map((l) => ({ ...l, id: ++stepSeq })));
  const [verify, setVerify] = useState(() => verifyDraft(job?.verify));
  const composed = source === "compose" || (source === "script" && usesCompose(steps));
  // docker compose jobs: how it goes up, and how long the containers are watched ("" the default, "0" off)
  const [upMode, setUpMode] = useState<UpMode>(job?.upMode ?? "replace");
  const [downServices, setDownServices] = useState<string[]>(job?.downServices ?? []);
  const typedFiles = files.some((f) => f.content) ? files : null;
  const downChoices = useDownChoices(editing && job ? job.id : null, typedFiles, composed && upMode === "some");
  const [watch, setWatch] = useState(job?.watch != null ? String(job.watch) : "");
  // 자동 배포할 서비스 (null: all): auto deploys start only these, and leave the others as they are.
  const [autoOnly, setAutoOnly] = useState<string[] | null>(job?.autoServices ?? null);
  const autoChoices = useDownChoices(editing && job ? job.id : null, typedFiles, composed && hook);
  const [sites, setSites] = useState<SiteDraft[]>(() => (job?.sites ?? []).map((x) => ({ ...x, id: ++stepSeq })));
  const [prot, setProt] = useState(job ? job.protected : true);
  const lock = job?.lock ?? true; // kept as saved: a job always deploys one run at a time now
  const [rb, setRb] = useState(job?.rollback ?? true);
  // Playbook variables (Git playbook jobs only).
  const [playVars, setPlayVars] = useState<VarDraft[]>(() => toDrafts(job?.playVars ?? []));
  const savedSecrets = job?.secretVarNames ?? [];
  // A copy can carry the source's secret values only for members who may set them.
  const copySecrets = copying && canEnv && savedSecrets.length > 0;
  // null: keep the saved secrets (edit) or copy them on the server (copy). A list: sent whole, replacing them.
  const [secretVars, setSecretVars] = useState<VarDraft[] | null>(null);
  const secretList = secretVars ?? [];
  /** Secret names in force: the typed list, else the saved (or copied) ones. */
  const secretNames = secretVars ? secretVars.map((v) => v.name.trim()) : editing || copySecrets ? savedSecrets : [];
  const [edGroups, setEdGroups] = useState<string[]>(job?.editors?.groups ?? []);
  const [edMembers, setEdMembers] = useState<string[]>(job?.editors?.members ?? []);
  const [cur, setCur] = useState(0);
  // New job: the furthest step reached, so the index can jump back to it.
  const [reached, setReached] = useState(copying ? JOB_STEPS.length - 1 : 0); // a copy is filled in: every step can be opened
  const [skipped, setSkipped] = useState<JobStepId[]>([]);
  const [guide, setGuide] = useState(initialGuide);
  const [busy, setBusy] = useState(false);
  const bodyRef = useRef<HTMLDivElement>(null);

  // A file + script job asks three pages: 배포 (name, servers, folder, files, .env), 스크립트, 설정 (images to track,
  // 권한, 안전장치). Older Compose apps keep file → 배포 → 설정. Git and built-in playbook jobs keep their own steps.
  const asDeploy = (st: (typeof JOB_STEPS)[number]) => (st.id === "target" ? { ...st, label: "배포 파일" } : st);
  const flow =
    source === "script"
      ? (["target", "script", "access", "links"] as JobStepId[]).map((id) => asDeploy(JOB_STEPS.find((st) => st.id === id)!))
      : scriptLike
        ? JOB_STEPS.filter((st) => st.id === source || st.id === "target" || st.id === "access" || st.id === "links").map(asDeploy)
        : JOB_STEPS.filter((st) => st.id !== "compose" && st.id !== "script" && (st.id !== "vars" || source === "git"));
  const step = flow[Math.min(cur, flow.length - 1)].id;
  const last = cur >= flow.length - 1;

  useEffect(() => {
    if (!inv && inventories[0]) setInv(inventories[0].name);
  }, [inventories, inv]);
  useEffect(() => {
    if (!envPick && envs[0]) setEnvPick(envs[0].name);
  }, [envs, envPick]);
  useEffect(() => {
    window.scrollTo({ top: 0 });
  }, [cur]);

  // Keys that fit the URL: SSH keys for git@/ssh:// (one is required), tokens for https (optional).
  const ssh = isSsh(url);
  const keyOptions = keys.filter((k) => k.kind === (ssh ? "ssh" : "token"));
  useEffect(() => {
    if (key && keyOptions.some((k) => k.name === key)) return;
    setKey(ssh ? keyOptions[0]?.name ?? NO_KEY : NO_KEY);
  }, [ssh, keys.length]); // re-pick when the scheme changes or a key is added

  // Same URL + branch as a connected repo: the server reuses it and ignores the key.
  const reused = allRepos.find((r) => r.url === url.trim() && r.branch === (branch.trim() || "main"));

  const invObj = inventories.find((i) => i.name === inv);
  const groups = useMemo(() => {
    const m: Record<string, Inventory["hosts"]> = {};
    invObj?.hosts.forEach((h) => (m[h.group] ??= []).push(h));
    return m;
  }, [invObj]);
  const hosts = invObj?.hosts.filter((h) => !targets.length || targets.includes(h.group)) ?? [];

  const envVars = parseEnv(envText);
  const envOn = envChoice === "on";
  // Variables the script and files use: Wharfline's own (자동) and the ones the env step should have.
  const autoVars = [
    ...BUILTIN_VARS,
    ...(scriptLike ? findFileImages(files).filter((fi) => !fi.fixed && fi.var).map((fi) => fi.var) : extras.map((x) => x.var))
      .filter(Boolean)
      .flatMap((v) => [`${v}_IMAGE`, `${v}_TAG`, `${v}_IMAGE_REF`]),
    ...(scriptLike ? findFileImages(files).filter((fi) => !fi.fixed && fi.var).map((fi) => fi.tagVar) : []),
  ];
  const varTexts = scriptLike ? [...(source === "script" ? steps.map((st) => st.run) : []), ...files.map((f) => f.content ?? "")] : [];
  const scriptVars = usedVars(varTexts).filter((v) => !SHELL_VARS.has(v));
  const defaulted = defaultedVars(varTexts);
  const neededVars = scriptVars.filter((v) => !autoVars.includes(v) && !defaulted.has(v));
  // Names the env step will provide: typed or uploaded values, or the saved set it uses.
  const savedNames = (name: string | null | undefined) => new Set((envs.find((e) => e.name === name)?.vars ?? []).map((x) => x.key));
  const envHas: Set<string> =
    envChoice === "keep"
      ? savedNames(job?.env)
      : !envOn
        ? new Set()
        : envMode === "existing"
          ? savedNames(envPick)
          : new Set(envVars.filter(([, val]) => val !== "").map(([k]) => k));

  // `image:` lines in the job's files: variables can be tracked; a fixed tag can be turned into a variable.
  const fileImages = scriptLike ? findFileImages(files) : [];
  const imageChoices = ((): ImageChoice[] => {
    const out: ImageChoice[] = [];
    const add = (text: string, version: string | null) => {
      const p = parseImage(text);
      if (!text.trim() || "error" in p || (version === "" && out.some((x) => x.version === ""))) return;
      if (!out.some((x) => x.ref === p.ref && x.version === version)) out.push({ ref: p.ref, version });
    };
    if (!scriptLike) tracks.forEach((t) => add(t.image, t.var));
    else if (files.some((f) => f.content === undefined)) {
      // The saved files' contents aren't loaded yet: the images the job has now.
      if (job?.image) add(job.image, "");
      (job?.extraImages ?? []).forEach((x) => add(x.ref, x.var || null));
    } else fileImages.forEach((fi) => add(fi.ref, fi.fixed ? null : fi.var));
    return out;
  })();
  const usedRepos = buildRepos.filter((r) => r.url.trim() || r.branch.trim() || r.images.length);

  /* ---------- Compose app ---------- */

  const composeText = files[0]?.content ?? "";
  const composePath = path.trim() || COMPOSE_FILE;
  /** The compose file keeps its own name when it is one docker compose finds (compose.yaml, docker-compose.yml, …). */
  const setComposeText = (t: string, fileName?: string) => {
    const name = fileName && isComposeName(fileName) ? fileName.split("/").pop()! : files[0]?.path && isComposeName(files[0].path) ? files[0].path : COMPOSE_FILE;
    setFiles(t ? [{ path: name, size: t.length, content: t }] : []);
    setFilesTouched(true);
  };
  // Script jobs: the compose file at the top of the uploaded files, the one `docker compose` reads in $SERVICE_PATH.
  const scriptCompose = files.find((f) => !f.path.includes("/") && isComposeName(f.path));
  const registries = useApi<{ registries: { host: string }[] }>(canResources ? "/registries" : null).data?.registries;
  // Hosts of the file's images with no registry saved: a private image there would fail to pull.
  const noRegistry = !canResources || !registries ? [] : [...new Set(fileImages.map((fi) => fi.ref.split("/")[0]))].filter((h) => h.includes(".") && h !== "docker.io" && !registries.some((r) => r.host === h));
  const repoError = (): string => {
    if (!reused && !/^(git@|ssh:\/\/|https:\/\/)/.test(url.trim())) return "저장소 주소를 확인해 주세요. 예: https://github.com/org/app.git";
    if (!PATH_RE.test(composePath) || !isComposeName(composePath))
      return "compose 파일은 docker-compose.yml, docker-compose.yaml, compose.yml, compose.yaml 중 하나예요. 예: deploy/compose.yaml";
    if (ssh && !reused && !key) return "SSH 주소는 SSH 키가 있어야 해요. 키를 추가하거나 HTTPS 주소를 넣어 주세요.";
    return "";
  };
  const loadCompose = async () => {
    const bad = repoError();
    if (bad) return fail(bad);
    setComposeBusy(true);
    try {
      const r = await api.post<{ content: string; commit: string }>("/compose/fetch", { url: url.trim(), branch: branch.trim() || "main", path: composePath, key: reused ? NO_KEY : key });
      setComposeText(r.content, composePath);
      toast(`${composePath}을(를) 불러왔어요`);
    } catch (e) {
      fail(errMsg(e));
    } finally {
      setComposeBusy(false);
    }
  };
  useEffect(() => {
    if (source !== "compose" || nameTouched) return;
    setName(composeName(composeFrom, url, composeText));
  }, [source, nameTouched, composeFrom, url, composeText]);
  // Editing: the job comes with file names only; load the contents so a Compose app shows its file and
  // the variables the files use (the env step's list) and their images are seen.
  useEffect(() => {
    if (!editing || !(job.compose || job.playbook.kind === "script") || !job.files.length) return;
    api.get<BundleFile[]>(`/jobs/${job.id}/files`).then(
      (fs) => setFiles(fs.map((f) => ({ ...f, size: f.size ?? (f.content ?? "").length }))),
      () => undefined,
    );
  }, [editing, job?.id]);
  const trackFixed = (fi: FileImage, quiet = false) => {
    const tagVar = `${fi.var}_TAG`;
    setFiles((prev) =>
      prev.map((f) =>
        f.path !== fi.path || f.content === undefined
          ? f
          : { ...f, content: f.content.replace(new RegExp(`(image:\\s*["']?)${escapeRe(fi.value)}`, "g"), `$1${fi.ref}:\${${tagVar}}`) },
      ),
    );
    setFilesTouched(true);
    if (!quiet) toast(`${fi.path}의 이미지를 \${${tagVar}}로 바꿨어요. 이제 버전이 기록돼요`);
  };

  /** Stop tracking an image: the file's ${NAME_TAG} goes back to its default tag, or latest. */
  const untrack = (fi: FileImage, quiet = false) => {
    const tag = fi.value.match(/:-([^}]+)\}$/)?.[1] ?? "latest";
    setFiles((prev) =>
      prev.map((f) =>
        f.path !== fi.path || f.content === undefined
          ? f
          : { ...f, content: f.content.replace(new RegExp(`(image:\\s*["']?)${escapeRe(fi.value)}`, "g"), `$1${fi.ref}:${tag}`) },
      ),
    );
    setFilesTouched(true);
    if (!quiet) toast(`${fi.ref}를 :${tag}로 고정했어요. 이제 버전을 추적하지 않아요`);
  };

  /** Client-side check of one step; the server validates everything again. */
  const validateStep = (id: JobStepId): string => {
    switch (id) {
      case "compose": {
        if (composeFrom === "git") {
          const bad = repoError();
          if (bad) return bad;
        }
        if ((!editing || filesTouched) && !composeText.trim()) return composeFrom === "git" ? "불러오기를 눌러 compose 파일을 가져와 주세요." : "compose 파일 내용을 넣어 주세요.";
        return name.trim() ? "" : "이름을 넣어 주세요.";
      }
      case "name":
        return name.trim() ? "" : "이름을 넣어 주세요.";
      case "playbook":
        if (source === "script") {
          const sp = servicePath.trim().replace(/\/+$/, "");
          if (servicePath.trim() && (!sp || !SERVICE_PATH_RE.test(sp))) return "서비스 경로는 /srv/api-server처럼 /로 시작하는 폴더예요. ..은 쓸 수 없어요.";
          return "";
        }
        if (source !== "git") return "";
        if (!reused && !/^(git@|ssh:\/\/|https:\/\/)/.test(url.trim()))
          return "저장소 주소를 확인해 주세요. 예: git@github.com:org/ansible.git 또는 https://github.com/org/ansible.git";
        if (!PATH_RE.test(path.trim())) return "플레이북 경로는 레포 안의 .yml 파일이에요. 예: deploy/app.yml";
        if (ssh && !reused && !key) return "SSH 주소는 SSH 키가 있어야 해요. 키를 추가하거나 HTTPS 주소를 넣어 주세요.";
        return "";
      case "script": {
        if (!steps.length) return "스크립트 단계를 하나 이상 넣어 주세요.";
        const bad = steps.findIndex((st) => !st.name.trim() || !st.run.trim());
        return bad >= 0 ? `${bad + 1}번째 단계의 이름과 명령을 적어 주세요.` : "";
      }
      case "target":
        if (source === "script" && !name.trim()) return "이름을 넣어 주세요.";
        if (!hosts.length) return "배포할 서버가 없어요. 인벤토리나 그룹을 바꿔 주세요.";
        if (!scriptLike) return "";
        {
          const sp = servicePath.trim().replace(/\/+$/, "");
          if (servicePath.trim() && (!sp || !SERVICE_PATH_RE.test(sp))) return "배포 폴더는 /srv/api-server처럼 /로 시작하는 폴더예요. ..은 쓸 수 없어요.";
        }
        if (source === "script" && takeFromRepo) {
          if (!/^(git@|ssh:\/\/|https?:\/\/)/.test(url.trim())) return "가져올 저장소 주소를 확인해 주세요. 예: https://github.com/org/app.git";
          if (ssh && !reused && (!key || key === NO_KEY)) return "SSH 주소는 SSH 키가 있어야 해요. 키를 고르거나 HTTPS 주소를 넣어 주세요.";
          if (!/(^|\/)(docker-)?compose([.-](prod|production|prd|live|release|deploy|deployment))?\.ya?ml$/i.test(path.trim()))
            return "가져올 compose 파일의 경로를 적어 주세요. 예: docker-compose.yml, deploy/compose.prod.yaml";
        }
        return validateStep("env"); // 배포 holds the .env too
      case "image": {
        if (source === "builtin" && !image.trim()) return "기본 플레이북은 띄울 이미지가 있어야 해요. 변수 이름을 비운 이미지를 넣어 주세요.";
        const seen = new Set<string>();
        for (const x of tracks) {
          const p = parseImage(x.image);
          if (!x.image.trim() || "error" in p) return `이미지 ${x.image || "(빈 칸)"}를 확인해 주세요.`;
          if (x.var && !VAR_RE.test(x.var)) return `변수 이름 "${x.var}"은(는) 영문 대문자, 숫자, _로 적어 주세요. 예: BACKEND`;
          if (seen.has(x.var)) return x.var ? `변수 이름 ${x.var}이(가) 두 번 쓰였어요.` : "변수 이름을 비운 이미지는 하나만 둘 수 있어요.";
          seen.add(x.var);
        }
        return "";
      }
      case "env":
        if (envOn && envMode !== "existing" && !envVars.length) return "인식된 .env 변수가 없어요. 필요 없다면 '없음'을 고르세요.";
        if (envOn && envMode === "existing" && !envPick) return "저장된 환경 변수를 골라 주세요.";
        return "";
      case "vars": {
        if (source !== "git") return "";
        // Names the job's extra images pass to the playbook (lower case, like runner.extra_vars).
        const imageVars = new Set(extras.filter((x) => x.var).flatMap((x) => [`${x.var}_image`, `${x.var}_tag`, `${x.var}_image_ref`].map((n) => n.toLowerCase())));
        const rows: [VarDraft, boolean][] = [
          ...playVars.filter((v) => v.name.trim() || v.value).map((v): [VarDraft, boolean] => [v, false]),
          ...secretList.map((v): [VarDraft, boolean] => [v, true]),
        ];
        const seen = new Set<string>(secretVars ? [] : secretNames);
        for (const [v, secret] of rows) {
          const n = v.name.trim();
          if (!n) return secret ? "비밀 변수 이름을 적어 주세요." : "변수 이름을 적어 주세요.";
          if (!PLAY_VAR_RE.test(n)) return `변수 이름 "${n}"은(는) 영문, 숫자, _로 적고 숫자로 시작할 수 없어요. 64자까지예요. 예: app_port`;
          if (WHARFLINE_PLAY_VARS.has(n) || imageVars.has(n) || ANSIBLE_CONN_RE.test(n) || ANSIBLE_MAGIC.has(n))
            return `변수 이름 ${n}은(는) Wharfline이나 Ansible 접속에 쓰는 이름이라 쓸 수 없어요.`;
          if (seen.has(n)) return `변수 이름 ${n}이(가) 두 번 쓰였어요.`;
          seen.add(n);
          if (v.value.length > PLAY_VAL_MAX) return `${n}의 값은 ${PLAY_VAL_MAX}자까지예요.`;
          if (secret && !v.value) return `비밀 변수 ${n}의 값을 넣어 주세요.`;
        }
        if (seen.size > PLAY_VAR_MAX) return `변수는 일반과 비밀을 합쳐 ${PLAY_VAR_MAX}개까지예요.`;
        return "";
      }
      case "access": {
        const badVerify = verifyError(verify) || (composed ? watchError(watch) || (upMode === "some" && !downServices.length ? "배포 방식에서 내릴 서비스를 하나 이상 골라 주세요." : "") : "");
        if (badVerify) return badVerify;
        if (fixedSafety) return ""; // the server keeps the saved rows
        if (delay.trim() && !/^\d{1,3}$/.test(delay.trim())) return "빌드 완료 대기 시간은 0에서 600 사이의 초로 적어 주세요.";
        if (delay.trim() && +delay > 600) return "빌드 완료 대기 시간은 600초까지 정할 수 있어요.";
        for (const r of usedRepos) {
          const u = r.url.trim();
          if (!u) return "빌드 레포 주소를 넣어 주세요.";
          const saved = editing && (job.buildRepos ?? []).some((x) => !x.url && x.repo === u); // saved without an address
          if (!saved && !isRepoUrl(u)) return `${u}: https://로 시작하는 저장소 주소를 그대로 붙여 넣어 주세요. 예: https://github.com/acme/web`;
          if (!pickedImages(r, imageChoices).length && imageChoices.some((x) => x.version !== null)) return `${u}: 이 레포가 빌드하는 이미지를 골라 주세요.`;
        }
        return "";
      }
      case "links": {
        const usedSites = sites.filter((x) => x.domain.trim() || x.target.trim());
        if (usedSites.length > 10) return "도메인은 10개까지 넣을 수 있어요.";
        const badDomain = usedSites.find((x) => !siteDomain(x.domain));
        if (badDomain) return `도메인 ${badDomain.domain || "(빈 칸)"}을(를) 확인해 주세요. 예: test.domain.com`;
        const badTarget = usedSites.find((x) => !SITE_TARGET.test(x.target.trim()));
        if (badTarget) return `${badTarget.domain}: 연결할 대상을 app:3000(서비스 이름:포트)이나 3000(서버의 포트)처럼 적어 주세요.`;
        const twice = usedSites.find((x, i) => usedSites.findIndex((y) => siteDomain(y.domain) === siteDomain(x.domain)) !== i);
        if (twice) return `도메인 ${siteDomain(twice.domain)}을(를) 두 번 넣었어요.`;
        const used = links.filter((l) => l.url.trim() || l.name.trim());
        if (used.length > 20) return "링크는 20개까지 넣을 수 있어요.";
        const bad = used.find((l) => !linkUrl(l.url));
        return bad ? `링크 ${bad.url || bad.name}의 주소를 확인해 주세요. 예: https://test.domain.com` : "";
      }
      default:
        return "";
    }
  };

  const fail = (m: string) => {
    toast(m, "error");
  };

  const goto = (i: number) => {
    setCur(i);
    setReached((r) => Math.max(r, i));
  };

  /** Index click on a new job: back freely; forward through filled-in steps, else stop at the first one to fill in and say why. */
  const pick = (i: number) => {
    if (i <= cur) return goto(i);
    for (let k = cur; k < i; k++) {
      const v = validateStep(flow[k].id);
      if (v) {
        if (k !== cur) goto(k);
        return fail(v);
      }
    }
    setSkipped((s) => s.filter((x) => x !== step));
    goto(i);
  };

  const next = () => {
    const v = validateStep(step);
    if (v) return fail(v);
    setSkipped((s) => s.filter((x) => x !== step));
    goto(cur + 1);
  };

  // Optional steps (new job only): image unless the built-in playbook needs one, and env.
  const varsEmpty = !playVars.length && !secretList.length && !secretNames.length;
  const skipLabel =
    mode !== "edit" && !scriptLike
      ? step === "image" && source !== "builtin"
        ? "추적 없이 진행"
        : step === "env"
          ? ".env 없이 진행"
          : step === "vars" && varsEmpty
            ? "변수 없이 진행"
            : null
      : null;
  const skip = () => {
    if (step === "image") setTracks([]);
    if (step === "env") setEnvChoice("none");
    setSkipped((s) => (s.includes(step) ? s : [...s, step]));
    goto(cur + 1);
  };

  /** Checks every step; jumps to the first one that fails. */
  const validateAll = (): boolean => {
    for (let i = 0; i < flow.length; i++) {
      const v = validateStep(flow[i].id);
      if (v) {
        setCur(i);
        fail(v);
        return false;
      }
    }
    return true;
  };

  const body = () => ({
    name: name.trim(),
    playbook:
      source === "git"
        ? { source: "git", url: url.trim(), branch: branch.trim() || "main", path: path.trim(), key: reused ? NO_KEY : key }
        : { source: source === "compose" ? "script" : source },
    // A Compose app: the server writes the steps from this.
    compose: source === "compose" ? { url: composeFrom === "git" ? url.trim() : "", branch: branch.trim() || "main", path: composeFrom === "git" ? composePath : "", key: composeFrom === "git" && !reused ? key : NO_KEY } : null,
    script: source === "script" ? steps.map(({ name: n, run }) => ({ name: n.trim(), run })) : [],
    servicePath: scriptLike ? servicePath.trim() : "",
    runUser: runUser.trim(),
    files: !scriptLike ? [] : mode !== "edit" || filesTouched ? files.map((f) => ({ path: f.path, content: f.content ?? "" })) : undefined,
    // SSH script jobs: the server reads the tracked images from the files.
    extraImages: scriptLike ? [] : extras.map((x) => ({ image: x.image.trim(), var: x.var })),
    inventory: inv,
    targets,
    image: scriptLike ? "" : image.trim(),
    envMode: envChoice === "keep" ? "keep" : envChoice === "copy" ? "copy" : !envOn ? "none" : envMode === "existing" ? "existing" : "paste",
    envName: envChoice === "copy" ? job?.env ?? null : envOn && envMode === "existing" ? envPick : null,
    envVars: envOn && envMode !== "existing" ? envVars : [],
    envText: envOn && envMode !== "existing" ? envText : null, // kept as written: comments and blank lines too
    // Playbook variables: Git playbook jobs only, the server rejects them elsewhere.
    playVars: source === "git" ? playVars.filter((v) => v.name.trim() || v.value).map((v) => [v.name.trim(), v.value]) : [],
    // null keeps the saved secrets (edit); a list replaces them, [] removes them all.
    secretVars:
      source !== "git" || secretVars === null || (!secretVars.length && !(editing && savedSecrets.length))
        ? null
        : secretVars.map((v) => [v.name.trim(), v.value]),
    ...(copying ? { copySecretVarsFrom: source === "git" && copySecrets && secretVars === null ? job.id : null } : {}),
    hook,
    hookRule,
    autoDelay: delay.trim() ? +delay : null,
    // File + script jobs: where the files come from; { url: "" } takes it off.
    ...(source === "script" ? { repoSource: takeFromRepo ? { url: url.trim(), branch: branch.trim() || "main", path: path.trim(), key: reused ? NO_KEY : key } : { url: "" } } : {}),
    detectChanges: ((source === "script" && takeFromRepo) || (source === "compose" && composeFrom === "git")) && detect,
    tagPerImage: perImage,
    buildRepos: usedRepos.map((r) => ({ url: r.url.trim(), branch: r.branch.trim(), images: pickedImages(r, imageChoices), on: r.on })),
    links: links.filter((l) => l.url.trim()).map((l) => ({ name: l.name.trim(), url: l.url.trim() })),
    ...(fixedSafety ? {} : { sites: sites.filter((x) => x.domain.trim() || x.target.trim()).map((x) => ({ domain: x.domain.trim(), target: x.target.trim() })) }),
    verify: verifyBody(verify),
    ...(composed ? { upMode, ...(upMode === "some" ? { downServices } : {}), watch: watch ? +watch : DEFAULT_WATCH, autoServices: hook ? autoOnly ?? [] : [] } : {}),
    protected: prot,
    lock,
    rollback: rb,
    editors: { groups: edGroups, members: edMembers },
  });

  const create = async () => {
    if (!validateAll()) return;
    setBusy(true);
    try {
      await api.post("/jobs", body());
      refresh();
      nav("/jobs", { replace: true });
      toast("배포 작업을 만들었어요");
    } catch (e) {
      fail(errMsg(e));
      setBusy(false);
    }
  };

  const save = async (then?: () => void) => {
    if (!job || !validateAll()) return;
    setBusy(true);
    const payload = body();
    const done = () => {
      (then ?? onClose)();
      refresh();
      toast("작업을 고쳤어요");
    };
    try {
      await api.put(`/jobs/${job.id}`, payload);
      done();
    } catch (e) {
      setBusy(false);
      if (e instanceof ApiError && e.sudoRequired) {
        // Pasting over an existing set writes a new version of its secrets: re-check the password and retry.
        // Replacing saved secret playbook variables follows the same rule.
        withSudo(secretVars && savedSecrets.length && envChoice !== "on" ? "비밀 변수 바꾸기" : "환경 변수 덮어쓰기", async () => {
          try {
            await api.put(`/jobs/${job.id}`, payload);
            done();
          } catch (e2) {
            if (e2 instanceof ApiError && e2.sudoRequired) throw e2;
            fail(errMsg(e2));
          }
        });
        return;
      }
      fail(errMsg(e));
    }
  };

  // Editing: leaving with edited files asks whether to save first (취소, the back link, any other page link).
  const [filesDirty, setFilesDirty] = useState(false);
  const askLeave = (go: () => void) => {
    if (!editing || !filesDirty) return go();
    openModal(
      (c) => (
        <YesNoModal
          title="수정된 파일이 있습니다. 저장하시겠습니까?"
          onYes={() => (c(), save(go))}
          onNo={() => (c(), go())}
          onCancel={c}
        />
      ),
      "sm",
    );
  };
  const askLeaveRef = useRef(askLeave);
  askLeaveRef.current = askLeave;
  useEffect(() => {
    if (!editing || !filesDirty) return;
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = (e.target as Element).closest?.("a[href]");
      const href = a?.getAttribute("href");
      if (!a || !href?.startsWith("/") || a.closest("[role=dialog]") || a.getAttribute("target")) return;
      e.preventDefault();
      e.stopPropagation();
      askLeaveRef.current(() => nav(href));
    };
    const onUnload = (e: BeforeUnloadEvent) => e.preventDefault();
    document.addEventListener("click", onClick, true);
    window.addEventListener("beforeunload", onUnload);
    return () => {
      document.removeEventListener("click", onClick, true);
      window.removeEventListener("beforeunload", onUnload);
    };
  }, [editing, filesDirty]); // eslint-disable-line react-hooks/exhaustive-deps

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    if (editing) save();
    else if (last) create();
    else next();
  };

  const keyHint = reused
    ? `이미 연결된 레포를 그대로 써요 · ${reused.auth}`
    : ssh
      ? key
        ? `${key}의 공개 키를 저장소의 Deploy key(읽기 전용)로 등록해 두세요.`
        : "SSH 주소는 SSH 키가 있어야 해요. 키를 추가하거나 HTTPS 주소를 넣어 주세요."
      : key
        ? "이 토큰으로 저장소를 읽어요. 읽기 전용 권한이면 충분해요."
        : "공개 저장소면 그대로 두고, 비공개 저장소면 토큰을 고르세요.";

  /* ---------- editors (access step) ---------- */

  const creator = editing ? job.createdBy : session?.me?.email ?? null;
  const allGroups = groupsRes.data?.groups ?? [];
  // Owner/Admin can always edit and Viewers never can, so only the other roles are worth picking.
  const pickable = (membersRes.data ?? []).filter((m) => m.role !== "Owner" && m.role !== "Admin" && m.role !== "Viewer" && m.email !== creator);
  const toggle = (list: string[], set: (v: string[]) => void, v: string) => set(list.includes(v) ? list.filter((x) => x !== v) : [...list, v]);

  const rollbackRule = useRollbackRule();
  const safetySummary = [prot && "운영 보호", rb && `실패 시 되돌리기${rollbackRule.suffix}`, hook && "자동 배포", composed && watch !== "0" && "올린 뒤 지켜보기", verify.on && "배포 후 확인"].filter(Boolean).join(", ") || "모두 꺼짐";
  const editorsSummary = (() => {
    const g = edGroups.map((id) => allGroups.find((x) => x.id === id)?.name ?? id);
    const parts = [g.length ? `그룹 ${g.join(", ")}` : "", edMembers.length ? `멤버 ${edMembers.length}명` : ""].filter(Boolean);
    return parts.length ? parts.join(" · ") : "Owner, Admin, 만든 사람만";
  })();
  const envSummary =
    envChoice === "keep"
      ? `${job?.env || "없음"} (지금 것 유지)`
      : !envOn
        ? "없음"
        : envMode === "existing"
          ? envPick
          : `붙여넣은 변수 ${envVars.length}개${editing && job.env ? ` → ${job.env}의 새 버전` : ""}`;

  const secretSummary =
    secretVars !== null
      ? `비밀 ${secretVars.length}개${editing && savedSecrets.length ? " (새로 넣음)" : ""}`
      : editing
        ? `비밀 ${savedSecrets.length}개${savedSecrets.length ? " (지금 것 유지)" : ""}`
        : copySecrets
          ? `비밀 ${savedSecrets.length}개 (값 복사)`
          : "비밀 0개";
  const varsSummary = `일반 ${playVars.filter((v) => v.name.trim()).length}개 · ${secretSummary}`;

  /* ---------- guide: a bubble that points at the input to fill ---------- */

  // Inputs of the current step in screen order.
  const tipOrder: TipId[] =
    step === "name"
      ? ["name"]
      : step === "playbook"
        ? source === "git"
          ? ["playbook.source", "playbook.url", "playbook.branch", "playbook.path", "playbook.key"]
          : source === "script"
            ? ["playbook.source"]
            : ["playbook.source", "playbook.builtin"]
        : step === "script"
          ? ["playbook.script"]
          : step === "target"
          ? scriptLike
            ? ([...(source === "script" ? ["name"] : []), "target.inv", "target.groups", "env", ...(envOn && envMode !== "existing" ? ["env.vars"] : [])] as TipId[])
            : ["target.inv", "target.groups"]
          : step === "image"
            ? ["image"]
            : step === "env"
              ? envOn && envMode !== "existing"
                ? ["env", "env.vars"]
                : ["env"]
              : step === "vars"
                ? ["vars.plain", "vars.secret"]
                : step === "access"
                  ? ["access.editors", "access.safety"]
                  : [];
  // Where the guide starts on a step: the first input that still needs something.
  const firstTip = (): TipId | null => {
    if (step === "script") return "playbook.script";
    if (step === "playbook" && source === "script") return "playbook.source";
    if (step === "playbook") return source === "builtin" ? "playbook.builtin" : !url.trim() ? "playbook.url" : !path.trim() ? "playbook.path" : "playbook.key";
    if (step === "env" && envOn && envMode !== "existing" && !envText.trim()) return "env.vars";
    return tipOrder[0] ?? null;
  };
  const [tip, setTipState] = useState<TipId | null>(null);
  const [tipSeq, setTipSeq] = useState(0);
  const setTip = (id: TipId | null) => {
    setTipState(id);
    setTipSeq((n) => n + 1);
  };
  const focusTip = (id: TipId, textOnly = false) => {
    setTip(id);
    requestAnimationFrame(() => {
      const spot = bodyRef.current?.querySelector<HTMLElement>(`[data-tip="${id}"]`);
      const el = spot?.querySelector<HTMLElement>(textOnly ? "input, textarea, [role=combobox]" : "input, textarea, [role=combobox], button, [tabindex='0']");
      el?.focus({ preventScroll: true });
      spot?.scrollIntoView({ block: "nearest" });
    });
  };
  useEffect(() => {
    const t = firstTip();
    if (!guide) return;
    if (t) focusTip(t, true);
    else setTip(null);
  }, [guide, step, source]); // a new step, or the playbook kind changed

  // Arriving at the env step: put the variables the script uses but nobody set yet, ready to fill in.
  useEffect(() => {
    const later = step === "access" && source === "script"; // the .env field is on the 배포 page, before the script
    if ((step !== "env" && !(step === "target" && scriptLike) && !later) || !canPaste || !neededVars.length) return;
    if (envChoice === "keep" || (envOn && envMode === "existing")) return; // a saved set: just show what it lacks
    const have = new Set(parseEnv(envText).map(([k]) => k));
    const missing = neededVars.filter((v) => !have.has(v));
    if (!missing.length) return;
    setEnvChoice("on");
    setEnvMode("paste");
    setEnvText((t) => (t.trim() ? `${t.replace(/\s+$/, "")}\n` : "") + missing.map((k) => `${k}=`).join("\n"));
    toast(later ? `스크립트에서 쓰는 변수 ${missing.length}개를 배포 파일 단계의 환경 변수에 넣어 뒀어요. 값을 채워 주세요.` : `스크립트에서 쓰는 변수 ${missing.length}개를 넣어 뒀어요. 값을 채워 주세요.`);
  }, [step]); // only when arriving at the step

  /** Variables from an uploaded .env: added to the env step, names already there are skipped. */
  const mergeEnv = (vars: string[][]) => {
    if (!vars.length || !canPaste) return;
    const have = new Set(parseEnv(envOn && envMode === "paste" ? envText : "").map(([k]) => k));
    const add = vars.filter(([k]) => !have.has(k));
    setEnvChoice("on");
    setEnvMode("paste");
    setEnvText((t) => ((envOn && envMode === "paste" && t.trim() ? `${t.replace(/\s+$/, "")}\n` : "") + add.map(([k, v]) => `${k}=${v}`).join("\n")));
    toast(add.length ? `.env의 변수 ${add.length}개를 환경 변수에 더했어요` : ".env의 변수는 이미 다 들어 있어요");
  };
  /** 저장소에서 자동으로 채우기: the draft's files, script and .env names replace what the form has. */
  const applyDraft = (d: RepoDraft, from: { url: string; branch: string; key: string }) => {
    if (d.kind === "compose" && d.composePath) {
      setTakeFromRepo(true);
      setUrl(from.url);
      setBranch(from.branch);
      setPath(d.composePath);
      setKey(from.key || NO_KEY);
    }
    let next: BundleFile[] = d.files.map((x) => ({ ...x }));
    // Images the repo builds itself follow a version: their written tag becomes ${NAME_TAG}, as 변수로 바꾸기 does.
    for (const fi of findFileImages(next).filter((x) => x.fixed && x.var && d.own.includes(x.ref)))
      next = next.map((x) =>
        x.path !== fi.path || x.content === undefined
          ? x
          : { ...x, content: x.content.replace(new RegExp(`(image:\\s*["']?)${escapeRe(fi.value)}`, "g"), `$1${fi.ref}:\${${fi.var}_TAG}`) },
      );
    setFiles(next);
    setFilesTouched(true);
    const st = d.steps ?? (d.guide ? SCRIPT_GUIDES[d.guide].steps : []);
    setSteps(st.map((x) => ({ ...x, id: ++stepSeq })));
    setNeededFile(null);
    if (!name.trim()) setName(d.name);
    if (d.env.length) mergeEnv(d.env);
    toast(`${d.composePath ?? "저장소"}에서 파일 ${next.length}개, 스크립트 ${st.length}단계를 채웠어요`);
  };
  const guideState = {
    on: guide,
    tip,
    seq: tipSeq,
    mode: editing ? ("edit" as const) : ("new" as const),
    builtin: source === "builtin",
    nextOf: (id: TipId) => tipOrder[tipOrder.indexOf(id) + 1] ?? null,
    focus: (id: TipId) => focusTip(id),
  };

  /* ---------- steps ---------- */

  const gitFields = (pathLabel: string, pathHolder: string, urlHolder: string) => (
              <div key="git" className="flex flex-col gap-3 animate-fade">
                {repos.length > 0 && (
                  <div className="flex flex-col gap-1.5">
                    <Hint>연결된 레포에서 고르기</Hint>
                    <div className="flex flex-wrap gap-1.5">
                      {repos.map((r) => {
                        const on = reused?.name === r.name;
                        return (
                          <button
                            key={r.name}
                            type="button"
                            onClick={() => {
                              setUrl(r.url);
                              setBranch(r.branch);
                            }}
                            aria-pressed={on}
                            title={r.url}
                            className={cx(
                              "inline-flex items-center gap-1.5 max-w-full h-7 px-2.5 rounded-lg border text-[12.5px] transition-colors",
                              on ? "border-accent bg-accent-soft text-accent" : "border-line-strong bg-surface hover:bg-hover",
                            )}
                          >
                            <Icon name="git" className="size-3.5 flex-none" />
                            <span className="font-medium truncate">{r.name}</span>
                            <span className={cx("font-mono text-[11px] flex-none", on ? "text-accent" : "text-faint")}>{r.branch}</span>
                            <span className={cx("text-[11px] truncate", on ? "text-accent" : "text-muted")}>· {r.auth}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}
                <Field label="저장소 URL" htmlFor="jUrl">
                  <TipSpot id="playbook.url">
                  <Input
                    id="jUrl"
                    mono
                    value={url}
                    onChange={(e) => setUrl(e.target.value)}
                    placeholder={urlHolder}
                    autoComplete="off"
                    spellCheck={false}
                  />
                  </TipSpot>
                </Field>
                <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)] gap-3">
                  <Field label="브랜치" htmlFor="jBranch">
                    <TipSpot id="playbook.branch">
                      <Input id="jBranch" mono value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="main" autoComplete="off" spellCheck={false} />
                    </TipSpot>
                  </Field>
                  <Field label={pathLabel} htmlFor="jPath">
                    <TipSpot id="playbook.path">
                      <Input id="jPath" mono value={path} onChange={(e) => setPath(e.target.value)} placeholder={pathHolder} autoComplete="off" spellCheck={false} />
                    </TipSpot>
                  </Field>
                </div>
                <Field
                  label={ssh ? "SSH 키" : "토큰"}
                  htmlFor="jKey"
                  hint={keyHint}
                  error={!reused && ssh && !key}
                  right={
                    !reused && (
                      <Button size="sm" variant="ghost" icon="plus" onClick={() => openModal((c) => <NewKeyModal onClose={c} />)}>
                        키 추가
                      </Button>
                    )
                  }
                >
                  <TipSpot id="playbook.key">
                  <Select id="jKey" value={reused ? NO_KEY : key} onChange={(e) => setKey(e.target.value)} disabled={!!reused} placeholder={ssh ? "SSH 키를 추가해 주세요" : undefined}>
                    {reused && <option value={NO_KEY}>연결된 레포의 인증을 그대로 써요 (플레이북 레포에서 바꿔요)</option>}
                    {!reused && !ssh && <option value={NO_KEY}>공개 저장소(키 없음)</option>}
                    {!reused &&
                      keyOptions.map((k) => (
                        <option key={k.id} value={k.name}>
                          {k.name} · {k.type}
                        </option>
                      ))}
                  </Select>
                  </TipSpot>
                </Field>
              </div>
  );

  /* ---------- file + script jobs (and older Compose apps): the pieces of their three pages ---------- */

  /** 예시 적용: the guide's steps replace the script. Files stay as uploaded; a missing one is pointed out. */
  const applyGuide = (g: ScriptGuide) => {
    setSteps(g.steps.map((st) => ({ ...st, id: ++stepSeq })));
    const id = (Object.keys(SCRIPT_GUIDES) as GuideId[]).find((k) => SCRIPT_GUIDES[k] === g) ?? "compose";
    setNeededFile(g.file ? { path: g.file.path, guide: id } : null);
    toast(`스크립트 ${g.steps.length}단계를 넣었어요`);
  };
  // Shown on the script page while the applied example's file is not among the uploaded ones.
  const missingFile = neededFile && !files.some((x) => fileServes(x.path, neededFile)) ? neededFile : null;

  // 배포 page: under the servers, the folder on them and the files put there.
  const detectField = (
    <Check
      checked={detect}
      onChange={setDetect}
      title="변경 감지"
      desc="지난 배포 이후 저장소 파일이 바뀌었으면, 배포 창에서 바뀐 내용을 확인해야 배포돼요. 자동 배포는 승인을 기다려요. 끄면 바뀐 파일이 그대로 배포돼요."
    />
  );
  // 설정 page: which `image:` lines follow a version.
  const tracked = fileImages.filter((fi) => !fi.fixed);
  // Tracked images by the tag variable they read: one variable, one version for all of them.
  const trackedGroups = [
    ...tracked
      .reduce((m, fi) => {
        const v = fi.tagVar || "IMAGE_TAG";
        const name = fi.ref.split("/").pop() ?? fi.ref;
        const names = m.get(v) ?? [];
        if (!names.includes(name)) names.push(name);
        return m.set(v, names);
      }, new Map<string, string[]>())
      .entries(),
  ];
  // 이미지마다 버전: images that read one variable, with the choice between a version each and one for all.
  const sharedHints = trackedGroups
    .filter(([, names]) => names.length > 1)
    .map(([v, names]) => (
      <Hint key={v}>
        {names.join(", ")}는 같은 변수 <span className="font-mono">${v}</span>를 써요.{" "}
        {perImage ? "버전은 이미지마다 따로 골라요." : "항상 같은 버전으로 올라가요."}{" "}
        <button type="button" className="link" onClick={() => setPerImage(!perImage)}>
          {perImage ? "항상 같은 버전으로 묶기" : "이미지마다 따로 고르기"}
        </button>
      </Hint>
    ));
  const deployFiles = (
    <>
      <Field
        label="배포 폴더"
        htmlFor="jServicePath"
        hint={
          <>
            서버의 이 폴더에 파일과 .env를 올리고 거기서 실행해요. 스크립트에서는 <span className="font-mono">$SERVICE_PATH</span>예요.{" "}
            {!servicePath.trim() && (
              <>
                비워 두면 <span className="font-mono">/srv/{slug(name) || "작업-이름"}</span>을 써요.
              </>
            )}
          </>
        }
      >
        <Input id="jServicePath" mono spellCheck={false} placeholder={`/srv/${slug(name) || "app"}`} value={servicePath} onChange={(e) => setServicePath(e.target.value)} />
      </Field>
      {source === "compose" ? (
        <Field label="올릴 파일">
          <div className="flex items-center gap-2 flex-wrap rounded-lg border border-line px-3 py-2 text-[12.5px]">
            <Icon name="file" className="size-3.5 text-faint flex-none" />
            <span className="font-mono">{composeFrom === "git" ? composePath.split("/").pop() || COMPOSE_FILE : files[0]?.path ?? COMPOSE_FILE}</span>
            <span className="text-muted">{composeFrom === "git" ? `저장소의 ${composePath} · 배포할 때 받아요` : "Compose 파일 단계에서 넣은 내용"}</span>
          </div>
          <ComposePreview content={composeText} servicePath={servicePath} jobName={name} />
        </Field>
      ) : (
        <>
          <Field
            label={
              <>
                저장소에서 가져오기 <span className="text-muted font-normal text-[12.5px]">선택</span>
              </>
            }
            hint="켜면 배포할 때마다 저장소의 compose 파일 폴더에서 compose 파일, override 파일, compose가 가리키는 파일을 새로 가져와요. 배포하는 버전과 같은 Git 태그가 있으면 그 태그의 파일, 없으면 브랜치의 파일이에요. 여기서 고친 파일은 다음 배포 때 저장소 것으로 바뀌어요."
          >
            <Switch checked={takeFromRepo} onChange={setTakeFromRepo} label="배포할 때 저장소에서 가져오기" />
            {takeFromRepo && (
              <>
                {gitFields("compose 파일 경로", "deploy/docker-compose.yml", "https://github.com/org/app.git")}
                {detectField}
              </>
            )}
          </Field>
          <FileBundleField
            jobId={editing ? job.id : null}
            filesVer={job?.filesVer ?? null}
            files={files}
            update={(fn) => {
              setFiles(fn);
              setFilesTouched(true);
            }}
            onEnv={mergeEnv}
            onDirty={setFilesDirty}
          />
          {scriptCompose?.content && <ComposePreview content={scriptCompose.content} servicePath={servicePath} jobName={name} fileName={scriptCompose.path} />}
          {sharedHints}
        </>
      )}
    </>
  );

  // 설정 page: which `image:` lines follow a version. Checking one writes ${NAME_TAG} into the file.
  const fromRepo = source === "compose" && composeFrom === "git";
  const openImages = () =>
    openModal(
      (c) => (
        <TrackImagesModal
          images={fileImages}
          fromRepo={fromRepo}
          manyFiles={files.length > 1}
          onClose={c}
          onApply={(want) => {
            const changed = fileImages.filter((fi) => want.has(imageKey(fi)) === fi.fixed);
            changed.forEach((fi) => (fi.fixed ? trackFixed(fi, true) : untrack(fi, true)));
            if (changed.length) toast(`추적하는 이미지를 ${want.size}개로 바꿨어요`);
          }}
        />
      ),
      "md",
    );
  // Under 자동 배포: which images it watches, with 설정하기 to change them.
  const trackedRow = (
    <div className="flex flex-col gap-2 px-3.5 pb-3">
      <div className="flex items-center gap-2 flex-wrap text-[12.5px]">
        <span className="font-medium">자동 배포 이미지</span>
        <span className="text-muted">{fileImages.length ? `${tracked.length}개 (총: ${fileImages.length}개)` : "파일에 image: 줄이 없어요"}</span>
        {fileImages.length > 0 && (
          <Button size="sm" icon="edit" onClick={openImages}>
            설정하기
          </Button>
        )}
      </div>
      {tracked.length > 0 ? (
        <div className="flex flex-col gap-1.5">
          <div className="flex flex-wrap gap-1.5">
            {trackedGroups.flatMap(([v, names]) =>
              (perImage && names.length > 1 ? names.map((n) => [n]) : [names]).map((group) => (
                <Chip key={`${v}:${group.join("+")}`} mono tone="ok">
                  {group.join(" + ")}
                </Chip>
              )),
            )}
          </div>
          {sharedHints}
        </div>
      ) : (
        fileImages.length > 0 && <Hint className="text-warn">추적하는 이미지가 없으면 새 버전을 알 수 없어서 자동 배포가 일어나지 않아요.</Hint>
      )}
    </div>
  );

  const renderStep = (id: JobStepId = step): React.ReactNode => {
    switch (id) {
      case "compose":
        return (
          <>
            <Field label="compose 파일">
              <div>
                <Seg
                  options={[
                    { value: "git", label: "Git 저장소에서" },
                    { value: "text", label: "직접 넣기" },
                  ]}
                  value={composeFrom}
                  onChange={setComposeFrom}
                />
              </div>
              {composeFrom === "git" ? (
                <>
                  {gitFields("compose 파일 경로", COMPOSE_FILE, "https://github.com/org/app.git")}
                  <div className="flex items-center gap-2 flex-wrap">
                    <Button icon="refresh" disabled={composeBusy} onClick={loadCompose}>
                      {composeBusy ? "불러오는 중…" : composeText ? "다시 불러오기" : "불러오기"}
                    </Button>
                    <Hint>배포할 때마다 그 버전 태그의 파일을 저장소에서 받아요. 태그가 없으면 이 브랜치의 파일을 써요.</Hint>
                  </div>
                  {detectField}
                  {composeText && <pre className="m-0 max-h-[180px] overflow-auto scroll-soft rounded-lg bg-surface-2 border border-line p-3 font-mono text-[12px]">{composeText}</pre>}
                  <ComposePreview content={composeText} servicePath={servicePath} jobName={name} />
                  {sharedHints}
                </>
              ) : (
                <>
                  <Textarea
                    className="font-mono text-[12.5px]"
                    rows={10}
                    aria-label="compose 파일 내용"
                    spellCheck={false}
                    placeholder={"services:\n  app:\n    image: ghcr.io/acme/app:${APP_VERSION}"}
                    value={composeText}
                    onChange={(e) => setComposeText(e.target.value)}
                  />
                  <ComposePreview content={composeText} servicePath={servicePath} jobName={name} />
                  {sharedHints}
                  <label className="text-[12.5px] text-muted">
                    또는 파일 열기{" "}
                    <input
                      type="file"
                      accept=".yml,.yaml"
                      onChange={async (e) => {
                        const f = e.target.files?.[0];
                        if (!f) return;
                        if (!isComposeName(f.name)) toast(`${f.name}: compose 파일 이름은 ${COMPOSE_NAMES.join(", ")} 중 하나여야 해서 ${COMPOSE_FILE}로 저장해요`);
                        setComposeText(await f.text(), f.name);
                      }}
                    />
                  </label>
                </>
              )}
            </Field>
            {noRegistry.length > 0 && (
              <Banner tone="warn" icon="alert" title={`${noRegistry.join(", ")} 레지스트리가 없어요`}>
                공개 이미지면 그대로 두세요. 비공개 이미지면 받을 수 있게 토큰을 등록해 주세요.{" "}
                <Button size="sm" variant="ghost" onClick={() => openModal((c) => <NewRegistryModal onClose={c} />)}>
                  레지스트리 추가
                </Button>
              </Banner>
            )}
            <Field label="이름" htmlFor="jName">
              <Input
                id="jName"
                value={name}
                onChange={(e) => {
                  setName(e.target.value);
                  setNameTouched(true);
                }}
                placeholder="api-server"
              />
            </Field>
          </>
        );

      case "name":
        return (
          <Field label="이름" htmlFor="jName">
            <TipSpot id="name">
              <Input id="jName" value={name} onChange={(e) => setName(e.target.value)} placeholder="api-server · production" autoFocus={!editing} />
            </TipSpot>
          </Field>
        );

      case "playbook":
        return (
          <Field label="배포 방법">
            <TipSpot id="playbook.source">
              <div>
              <Seg
                options={[
                  { value: "git", label: "Git 레포" },
                  { value: "script", label: "SSH 스크립트" },
                  { value: "builtin", label: "기본 플레이북" },
                ]}
                value={source}
                onChange={(s) => {
                  setSource(s);
                  if (s === "compose" || s === "script") setCur(0);
                }}
              />
              </div>
            </TipSpot>
            {source === "git" ? (
              gitFields("플레이북 경로", "deploy/app.yml", "git@github.com:org/ansible.git")
            ) : source === "script" ? (
              <div key="script" className="flex flex-col gap-3 animate-fade">
                <Field label="서비스 경로" htmlFor="jServicePath" hint={<>스크립트에서 <span className="font-mono">$SERVICE_PATH</span>로 써요.</>}>
                  <Input id="jServicePath" mono spellCheck={false} placeholder={`/srv/${slug(name) || "app"}`} value={servicePath} onChange={(e) => setServicePath(e.target.value)} />
                </Field>
                <FileBundleField
                  jobId={editing ? job.id : null}
                  filesVer={job?.filesVer ?? null}
                  files={files}
                  update={(fn) => {
                    setFiles(fn);
                    setFilesTouched(true);
                  }}
                  onEnv={mergeEnv}
                  onDirty={setFilesDirty}
                />
                {scriptCompose?.content && <ComposePreview content={scriptCompose.content} servicePath={servicePath} jobName={name} fileName={scriptCompose.path} />}
                {sharedHints}
                {fileImages.length > 0 && (
                  <Field label="추적하는 이미지">
                    <div className="flex flex-col rounded-lg border border-line divide-y divide-line">
                      {fileImages.map((fi) => (
                        <div key={`${fi.path}:${fi.value}`} className="flex items-center gap-2 px-3 py-2 text-[12.5px] min-w-0 flex-wrap">
                          <span className="font-mono truncate min-w-0 flex-1" title={`${fi.path}: image: ${fi.value}`}>
                            {fi.ref}
                          </span>
                          {fi.fixed ? (
                            <>
                              <span className="text-muted">
                                <span className="font-mono">:{fi.tag ?? "latest"}</span> 고정 · 새 버전이 오면 다시 배포만 해요
                              </span>
                              <Button size="sm" variant="ghost" onClick={() => trackFixed(fi)}>
                                변수로 바꾸기
                              </Button>
                            </>
                          ) : (
                            <Chip mono tone="ok">{"$" + (fi.tagVar || "IMAGE_TAG")}</Chip>
                          )}
                        </div>
                      ))}
                    </div>
                  </Field>
                )}
              </div>
            ) : (
              <TipSpot id="playbook.builtin">
              <div key="builtin" className="flex gap-2.5 items-start rounded-lg bg-surface-2 border border-line px-3.5 py-3 text-[13px] animate-fade">
                <Icon name="box" className="size-4 mt-px flex-none text-accent" />
                <div className="min-w-0">
                  <b className="block font-semibold mb-0.5">
                    Wharfline 기본 플레이북 <span className="font-mono font-normal text-[12px] text-muted">container.yml</span>
                  </b>
                  <span className="text-muted">이미지 하나를 .env와 함께 컨테이너로 띄워요.</span>
                </div>
              </div>
              </TipSpot>
            )}
          </Field>
        );

      case "script":
        return (
          <>
            <Field
              label="스크립트"
              hint={
                <>
                  단계마다 모든 서버에서 차례로 실행해요. 배포 폴더는 <span className="font-mono">$SERVICE_PATH</span>예요.
                </>
              }
            >
              {missingFile && (
                <Banner tone="warn" icon="alert" title={`${missingFile.path} 파일이 필요해요`}>
                  <span className="block">이 스크립트는 배포 폴더의 <span className="font-mono">{missingFile.path}</span>를 써요. 배포 파일 단계에서 올려 주세요.</span>
                  <span className="mt-2 flex flex-wrap gap-1.5">
                    <Button size="sm" onClick={() => goto(flow.findIndex((st) => st.id === "target"))}>
                      배포 파일 단계로 가기
                    </Button>
                    <Button size="sm" variant="ghost" icon="book" onClick={() => openModal((c) => <ScriptGuideModal guide={SCRIPT_GUIDES[missingFile.guide]} onUse={applyGuide} onClose={c} />, "md")}>
                      샘플 보기
                    </Button>
                  </span>
                </Banner>
              )}
              <div className="grid grid-cols-[repeat(auto-fit,minmax(200px,1fr))] gap-2">
                {(Object.keys(SCRIPT_GUIDES) as GuideId[]).map((id) => (
                  <div key={id} className="rounded-lg border border-line bg-surface-2 px-3.5 py-3 flex flex-col gap-1 text-[13px]">
                    <b className="font-semibold">{SCRIPT_GUIDES[id].title}</b>
                    <span className="text-muted text-[12.5px]">{SCRIPT_GUIDES[id].summary}</span>
                    <div className="mt-1 flex flex-wrap gap-1.5">
                      <Button size="sm" variant="primary" icon="check" onClick={() => applyGuide(SCRIPT_GUIDES[id])}>
                        바로 적용
                      </Button>
                      <Button size="sm" icon="book" onClick={() => openModal((c) => <ScriptGuideModal guide={SCRIPT_GUIDES[id]} onUse={applyGuide} onClose={c} />, "md")}>
                        예시 보기
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
              <TipSpot id="playbook.script">
                <ScriptEditor steps={steps} onChange={setSteps} />
              </TipSpot>
            </Field>
          </>
        );

      case "target": {
        const targetField = (
          <Field
            label="배포 대상"
            right={
              <span className="flex gap-1">
                <Button size="sm" variant="ghost" icon="plus" onClick={() => openModal((c) => <NewInventoryModal onClose={c} onCreated={(i) => setInv(i.name)} />)}>
                  인벤토리 추가
                </Button>
                {invObj && (
                  <Button size="sm" variant="ghost" icon="plus" onClick={() => openModal((c) => <NewHostModal inventory={invObj} onClose={c} />)}>
                    서버 추가
                  </Button>
                )}
              </span>
            }
            hint={!inventories.length ? "인벤토리가 없어요. 인벤토리를 먼저 추가하세요." : hosts.length ? `서버 ${hosts.length}대` : "이 인벤토리에 서버가 없어요. 서버를 추가하세요."}
            error={!!invObj && !hosts.length}
          >
            <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-2">
              <TipSpot id="target.inv">
              <Select
                id="jInv"
                aria-label="인벤토리"
                value={inv}
                onChange={(e) => {
                  setInv(e.target.value);
                  setTargets([]);
                }}
                placeholder="인벤토리 선택"
              >
                {inventories.map((i) => (
                  <option key={i.id} value={i.name}>
                    {i.name} · 서버 {i.hosts.length}대
                  </option>
                ))}
              </Select>
              </TipSpot>
              <TipSpot id="target.groups">
                <GroupSelect groups={groups} value={targets} onChange={setTargets} />
              </TipSpot>
            </div>
            {hosts.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {hosts.slice(0, 8).map((h) => (
                  <Chip key={h.name} mono>
                    {h.name} <span className="text-faint">{h.ip}</span>
                  </Chip>
                ))}
                {hosts.length > 8 && <Chip>+{hosts.length - 8}대</Chip>}
              </div>
            )}
          </Field>
        );
        return scriptLike ? (
          <>
            {source === "script" && !editing && <RepoAutofill onApply={applyDraft} />}
            {source === "script" && (
              <Field label="이름" htmlFor="jName">
                <TipSpot id="name">
                  <Input id="jName" value={name} onChange={(e) => setName(e.target.value)} placeholder="api-server · production" />
                </TipSpot>
              </Field>
            )}
            {targetField}
            <RunUserField value={runUser} onChange={setRunUser} inventory={invObj} />
            {deployFiles}
            {renderStep("env")}
          </>
        ) : (
          <>
            {targetField}
            <RunUserField value={runUser} onChange={setRunUser} inventory={invObj} />
          </>
        );
      }

      case "image":
        return (
          <Field
            label={
              <>
                버전 추적 {source === "builtin" ? <span className="text-accent font-normal text-[12.5px]">필수</span> : <span className="text-muted font-normal text-[12.5px]">선택</span>}
              </>
            }
            hint="추적하는 이미지에 새 버전이 오면 자동 배포하고, 실행할 때 고른 버전을 변수로 넘겨요."
            right={
              <Button size="sm" variant="ghost" icon="plus" title="비공개 이미지를 받을 토큰을 등록해요" onClick={() => openModal((c) => <NewRegistryModal onClose={c} />)}>
                레지스트리 추가
              </Button>
            }
          >
            {fileImages.length > 0 && (
              <div className="flex flex-col rounded-lg border border-line divide-y divide-line">
                <span className="px-3 py-1.5 text-[12px] text-muted bg-surface-2">파일에 있는 이미지</span>
                {fileImages.map((fi) => {
                  const tracked = tracks.some((t) => t.var === fi.var && parseImage(t.image) && "ref" in parseImage(t.image) && (parseImage(t.image) as { ref: string }).ref === fi.ref);
                  return (
                    <div key={`${fi.path}:${fi.value}`} className="flex items-center gap-2 px-3 py-2 text-[12.5px] min-w-0 flex-wrap">
                      <span className="font-mono truncate min-w-0 flex-1" title={`${fi.path}: image: ${fi.value}`}>
                        {fi.value}
                      </span>
                      {fi.fixed ? (
                        <>
                          <Chip tone="warn">버전이 박혀 있어요</Chip>
                          <Button size="sm" onClick={() => trackFixed(fi)}>
                            변수로 바꾸고 추적
                          </Button>
                        </>
                      ) : tracked ? (
                        <Chip tone="ok">추적 중</Chip>
                      ) : (
                        <Button size="sm" onClick={() => setTracks((t) => [...t, { id: ++stepSeq, image: fi.ref, var: fi.var }])}>
                          추적하기
                        </Button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
            <TipSpot id="image">
              <ExtraImagesEditor items={tracks} onChange={setTracks} mainLocked={source === "builtin"} />
            </TipSpot>
          </Field>
        );

      case "env": {
        const opts: { value: EnvChoice; label: string }[] = editing
          ? [
              { value: "keep", label: "지금 것 유지" },
              { value: "on", label: "바꾸기" },
              { value: "none", label: "없음" },
            ]
          : copying && job?.env
            ? [
                { value: "copy", label: "값 복사" },
                { value: "on", label: "고르기" },
                { value: "none", label: "없음" },
              ]
            : [
                { value: "on", label: "넣기" },
                { value: "none", label: "없음" },
              ];
        const hint =
          envChoice === "keep"
            ? job?.env
              ? null
              : "지금은 환경 변수가 없어요."
            : envChoice === "none"
              ? editing && job?.env
                ? "저장하면 .env 없이 배포해요."
                : null
              : editing && job?.env && envMode !== "existing"
                ? <><span className="font-mono">{job.env}</span>의 새 버전으로 저장해요. 저장할 때 비밀번호를 다시 물어요.</>
                : null;
        return (
          <Field
            label={
              <>
                환경 변수 <span className="text-muted font-normal text-[12.5px]">선택</span>
              </>
            }
            right={
              <span data-tip="env">
                <Seg options={opts} value={envChoice} onChange={setEnvChoice} />
              </span>
            }
            hint={hint}
          >
            <TipSpot id="env" arrow="right" className="contents">
              {null}
            </TipSpot>
            {envChoice === "copy" && (
              <div className="rounded-lg bg-surface-2 border border-line px-3.5 py-2.5 text-[13px] flex items-start gap-2">
                <Icon name="copy" className="size-4 mt-px flex-none text-faint" />
                <span>
                  <span className="font-mono">{job?.env}</span>의 값을 복사해 이 작업만 쓰는 새 세트를 만들어요. 원래 작업의 값은 그대로이고, 한쪽을 고쳐도 다른 쪽은 바뀌지 않아요.
                  같은 세트를 함께 쓰려면 "고르기"에서 <span className="font-mono">{job?.env}</span>를 고르세요.
                </span>
              </div>
            )}
            {envChoice === "keep" && (
              <div className="rounded-lg bg-surface-2 border border-line text-[13px]">
                <div className="flex items-center gap-2 px-3.5 py-2.5">
                  <Icon name="file" className="size-4 flex-none text-faint" />
                  {job?.env ? <span className="font-mono truncate flex-1 min-w-0">{job.env}</span> : <span className="text-muted flex-1">없음</span>}
                  {job?.env && (canEnv || shownEnv?.canEdit) && (
                    <Button size="sm" variant="ghost" icon="edit" onClick={showEnv}>
                      {canEnv ? "편집기" : "값 바꾸기"}
                    </Button>
                  )}
                </div>
              </div>
            )}
            {envOn && (
              <TipSpot id="env.vars">
                <EnvSource
                  text={envText}
                  setText={setEnvText}
                  mode={envMode}
                  setMode={setEnvMode}
                  existing={envs.filter((e) => e.canAttach || (editing && e.name === job?.env)).map((e) => e.name)}
                  picked={envPick}
                  setPicked={setEnvPick}
                  existingOnly={!canPaste}
                />
              </TipSpot>
            )}
            {scriptVars.length > 0 && (
              <div className="flex flex-col gap-1.5 rounded-lg border border-line bg-surface-2 px-3 py-2.5">
                <span className="text-[12px] text-muted">스크립트와 파일에서 쓰는 변수</span>
                <div className="flex flex-wrap gap-1.5">
                  {scriptVars.map((v) => {
                    const auto = autoVars.includes(v);
                    const set = envHas.has(v);
                    const dflt = defaulted.has(v);
                    return (
                      <Chip key={v} mono tone={auto || set || dflt ? "neutral" : "warn"}>
                        {v} <span className="font-sans text-faint">{auto ? "자동" : set ? "넣음" : dflt ? "기본값" : "값 필요"}</span>
                      </Chip>
                    );
                  })}
                </div>
              </div>
            )}
          </Field>
        );
      }

      case "vars": {
        return (
          <>
            <Field
              label={
                <>
                  변수 <span className="text-muted font-normal text-[12.5px]">선택</span>
                </>
              }
              hint={<>플레이북에 <span className="font-mono">-e</span>로 넘겨요. 실행 기록에 값이 그대로 보여요.</>}
            >
              <TipSpot id="vars.plain">
                <VarRows items={playVars} onChange={setPlayVars} addLabel="변수 더하기" />
              </TipSpot>
            </Field>
            <Field
              label={
                <>
                  비밀 변수 <span className="text-muted font-normal text-[12.5px]">선택</span>
                </>
              }
              hint={canEnv ? "암호화해 저장하고, 저장한 뒤에는 값을 다시 보여주지 않아요. 실행 기록에는 ••••로 보여요." : "비밀 변수는 Owner나 Admin만 넣거나 바꿀 수 있어요."}
              right={
                secretVars !== null &&
                (editing || copySecrets) &&
                savedSecrets.length > 0 && (
                  <Button size="sm" variant="ghost" onClick={() => setSecretVars(null)}>
                    {editing ? "지금 것 유지" : "값 복사로 되돌리기"}
                  </Button>
                )
              }
            >
              <TipSpot id="vars.secret">
                {secretVars === null && secretNames.length > 0 ? (
                  <div className="flex items-center gap-2 flex-wrap rounded-lg bg-surface-2 border border-line px-3.5 py-2.5 text-[13px]">
                    <Icon name="lock" className="size-4 flex-none text-faint" />
                    <span className="flex flex-wrap gap-1.5 flex-1 min-w-0">
                      {secretNames.map((n) => (
                        <Chip key={n} mono>
                          {n}
                        </Chip>
                      ))}
                    </span>
                    {canEnv && (
                      <Button size="sm" variant="ghost" onClick={() => setSecretVars(secretNames.map((n) => ({ id: ++stepSeq, name: n, value: "" })))}>
                        값 바꾸기
                      </Button>
                    )}
                  </div>
                ) : canEnv ? (
                  <VarRows items={secretList} onChange={(x) => setSecretVars(x)} addLabel="비밀 변수 더하기" secret />
                ) : (
                  <Hint>{copying && savedSecrets.length ? "원래 작업의 비밀 변수는 복사하지 않아요." : "비밀 변수가 없어요."}</Hint>
                )}
              </TipSpot>
              {secretVars !== null && editing && savedSecrets.length > 0 && <Hint>저장하면 지금 비밀 변수를 이 목록으로 바꿔요. 저장할 때 비밀번호를 다시 물어요.</Hint>}
            </Field>
          </>
        );
      }

      case "access":
        return (
          <>
            <Field
              label="권한"
              hint="이 작업을 보고 고칠 수 있는 그룹과 멤버예요. Owner, Admin, 만든 사람은 항상 돼요. 여기 없는 멤버에게는 작업과 실행 기록이 보이지 않아요(그룹에 든 Viewer는 보기만 해요)."
            >
              <TipSpot id="access.editors">
              <Field
                label="그룹"
                right={
                  session?.me?.role === "Owner" && (
                    <Button
                      size="sm"
                      variant="ghost"
                      icon="plus"
                      onClick={() =>
                        openModal(
                          (c) => <GroupModal repos={groupsRes.data?.repos ?? []} members={membersRes.data ?? []} onClose={c} onCreated={(g) => setEdGroups((x) => [...x, g.id])} />,
                          "md",
                        )
                      }
                    >
                      그룹 추가
                    </Button>
                  )
                }
              >
                {groupsRes.error ? (
                  <Hint>그룹 목록을 불러오지 못했어요.</Hint>
                ) : !allGroups.length ? (
                  <Hint>{groupsRes.data ? "아직 그룹이 없어요." : "불러오는 중…"}</Hint>
                ) : (
                  <div className="flex flex-wrap gap-1.5">
                    {allGroups.map((g) => {
                      const on = edGroups.includes(g.id);
                      return (
                        <button
                          key={g.id}
                          type="button"
                          aria-pressed={on}
                          onClick={() => toggle(edGroups, setEdGroups, g.id)}
                          className={cx(
                            "inline-flex items-center gap-1.5 max-w-full h-7 px-2.5 rounded-lg border text-[12.5px] transition-colors",
                            on ? "border-accent bg-accent-soft text-accent" : "border-line-strong bg-surface hover:bg-hover",
                          )}
                        >
                          <Icon name={on ? "check" : "users"} className="size-3.5 flex-none" />
                          <span className="font-medium truncate">{g.name}</span>
                          <span className={cx("text-[11px] flex-none", on ? "text-accent" : "text-faint")}>{g.members.length}명</span>
                        </button>
                      );
                    })}
                  </div>
                )}
              </Field>
              </TipSpot>
              <Field label="멤버">
                {membersRes.error ? (
                  <Hint>멤버 목록을 불러오지 못했어요.</Hint>
                ) : !pickable.length ? (
                  <Hint>{membersRes.data ? "따로 고를 멤버가 없어요." : "불러오는 중…"}</Hint>
                ) : (
                  <div className="flex flex-col rounded-lg border border-line px-2 py-1 max-h-[180px] overflow-auto scroll-soft">
                    {pickable.map((m) => (
                      <Check
                        key={m.email}
                        checked={edMembers.includes(m.email)}
                        onChange={() => toggle(edMembers, setEdMembers, m.email)}
                        title={
                          <>
                            <span className="font-medium">{m.name}</span> <span className="text-faint text-[12px]">{m.role}</span>
                          </>
                        }
                        desc={m.email}
                      />
                    ))}
                  </div>
                )}
              </Field>
            </Field>
            <Field
              label={
                <>
                  빌드 레포 <span className="text-muted font-normal text-[12.5px]">선택</span>
                </>
              }
              hint={
                fixedSafety
                  ? "빌드 레포는 Owner나 Admin만 바꿀 수 있어요."
                  : "보통은 비워 두세요. 이미지를 푸시할 때 웹훅이 레포를 알려 주면 저절로 연결돼요. 연결되지 않은 이미지만 레포를 한 번 고르면, 같은 이미지를 쓰는 다른 작업에도 연결돼요."
              }
            >
              <BuildRepoRows items={buildRepos} choices={imageChoices} onChange={setBuildRepos} disabled={fixedSafety} />
            </Field>
            {composed && (
              <Field label="배포 방식" hint="배포할 때마다 기본으로 쓰는 방식이에요. 배포하기 창에서 이번 한 번만 다르게 고를 수도 있어요. 자동 배포도 이 방식을 써요.">
                <UpModeField value={upMode} onChange={setUpMode} picked={downServices} onPick={setDownServices} choices={downChoices} />
              </Field>
            )}
            <Field label="안전장치">
              <TipSpot id="access.safety">
              <div className="flex flex-col rounded-lg border border-line divide-y divide-line">
                <div>
                  <Toggle
                    checked={hook}
                    onChange={setHook}
                    disabled={fixedSafety}
                    title="자동 배포"
                    desc={
                      usedRepos.some((r) => r.on === "build")
                        ? "빌드가 성공하면 배포해요. 빌드가 올린 태그가 있으면 규칙에 맞을 때만 그 태그로, 없으면 기본 태그로 배포해요."
                        : "고른 규칙에 맞는 새 버전이 올라오고 그 빌드가 성공하면 배포해요."
                    }
                  />
                  {hook && <HookRulePicker value={hookRule} onChange={setHookRule} disabled={fixedSafety} />}
                  {hook && (
                    <div className="flex flex-col gap-1 px-3.5 pb-3">
                      <label htmlFor="job-auto-delay" className="text-[12.5px] font-semibold text-fg">
                        빌드 완료 대기 시간(초)
                      </label>
                      <div className="flex items-center gap-2">
                        <Input
                          id="job-auto-delay"
                          mono
                          inputMode="numeric"
                          className="!w-[110px]"
                          disabled={fixedSafety}
                          placeholder={String(session?.autoDelayDefault ?? 20)}
                          value={delay}
                          onChange={(e) => setDelay(e.target.value.replace(/[^\d]/g, "").slice(0, 3))}
                        />
                        <span className="text-[12px] text-muted">비우면 기본값 {session?.autoDelayDefault ?? 20}초</span>
                      </div>
                      <span className="text-[12px] text-muted">
                        새 버전이 올라오거나 빌드가 끝나면 이만큼 기다렸다가 배포해요. 그사이 올라온 이미지는 한 번에 같이 나가요. 한 레포만 보는 작업은 짧게(예: 5~10초) 해도 돼요.
                      </span>
                    </div>
                  )}
                  {hook && scriptLike && trackedRow}
                  {hook && composed && (autoChoices.list?.length ?? 0) > 1 && (
                    <div className="flex flex-col gap-1.5 px-3.5 pb-3">
                      <span className="text-[12.5px] font-semibold text-fg">자동 배포할 서비스</span>
                      <PickDeploy choices={autoChoices} picked={autoOnly} onPick={setAutoOnly} label="자동 배포할 서비스" disabled={fixedSafety} />
                      <span className="text-[12px] text-muted">
                        고른 서비스만 자동으로 새로 띄워요. 고르지 않은 서비스만 쓰는 이미지에 새 버전이 올라와도 자동 배포하지 않아요. 수동 배포는 배포 창에서 따로 골라요.
                      </span>
                    </div>
                  )}
                </div>
                <Toggle
                  checked={prot}
                  onChange={setProt}
                  disabled={fixedSafety}
                  title="운영 보호"
                  desc="Deployer는 승인을 받아야 실행돼요."
                />
                {fixedSafety && <div className="px-3.5 py-2 text-[12px] text-muted">운영 보호와 자동 배포는 Owner나 Admin만 바꿀 수 있어요.</div>}
                <Toggle checked={rb} onChange={setRb} title="실패 시 되돌리기" desc={rollbackRule.desc(prot)} />
                {composed && <WatchField value={watch} onChange={setWatch} />}
                <VerifyField value={verify} onChange={setVerify} />
              </div>
              </TipSpot>
            </Field>
          </>
        );

      case "links":
        return (
          <>
          <Field
            label={
              <>
                도메인 <span className="text-muted font-normal text-[12.5px]">선택</span>
              </>
            }
            hint={
              fixedSafety
                ? "도메인은 Owner와 Admin만 바꿀 수 있어요."
                : "배포가 끝나면 배포한 서버의 nginx 프록시(/srv/nginx)에 도메인을 연결하고 https 인증서를 받아요. 서버에서 add-site.sh를 실행하는 것과 같아요. 서버에 nginx 프록시가 설치돼 있고, 도메인의 DNS가 그 서버를 가리켜야 해요. 뺀 도메인은 다음 배포 때 서버에서도 빠져요."
            }
          >
            <SiteRows items={sites} onChange={setSites} disabled={fixedSafety} />
          </Field>
          <Field
            label={
              <>
                링크 <span className="text-muted font-normal text-[12.5px]">선택</span>
              </>
            }
            hint="배포한 서비스의 주소예요. 작업 목록과 작업 화면에서 바로 열 수 있고, 배포 확인 주소(/api/hooks/status)도 배포가 끝나면 이 링크를 알려 줘요."
          >
            <LinkRows items={links} onChange={setLinks} />
          </Field>
          </>
        );

      case "review": {
        const rows: [JobStepId, string, React.ReactNode][] = [
          ["name", "이름", name.trim() || <span className="text-faint">없음</span>],
          [
            "playbook",
            "배포 방법",
            source === "script" ? (
              <>
                SSH 스크립트 · {steps.length}단계 <span className="text-muted text-[12.5px]">({steps.map((st) => st.name.trim() || "이름 없음").join(" → ")})</span>
                <span className="block font-mono text-[12px] text-muted">{servicePath.trim().replace(/\/+$/, "") || `/srv/${slug(name) || "app"}`}</span>
              </>
            ) : source === "builtin" ? (
              <>
                기본 플레이북 <span className="font-mono text-[12px] text-muted">container.yml</span>
              </>
            ) : (
              <span className="font-mono text-[12.5px] break-all">
                {url.trim() || "-"} <span className="text-faint">·</span> {branch.trim() || "main"} <span className="text-faint">·</span> {path.trim() || "-"}
              </span>
            ),
          ],
          ...(source === "script" && files.length
            ? ([["playbook", "파일", <span className="font-mono text-[12.5px] break-all">{files.map((f) => f.path).join(", ")}</span>]] as [JobStepId, string, React.ReactNode][])
            : []),
          ["target", "배포 대상", `${inv || "-"} · ${targets.length ? targets.join(", ") : "전체"} · 서버 ${hosts.length}대`],

          [
            "image",
            "버전 추적",
            source === "script" ? (
              fileImages.length ? (
                <span className="font-mono text-[12.5px] break-all">
                  {fileImages.map((fi) => (fi.fixed ? `${fi.ref}:${fi.tag ?? "latest"}` : `${fi.ref} → ` + "$" + (fi.tagVar || "IMAGE_TAG"))).join(", ")}
                </span>
              ) : (
                <span className="text-faint">파일에 이미지가 없어요</span>
              )
            ) : tracks.length ? (
              <span className="font-mono text-[12.5px] break-all">{tracks.map((t) => `${t.var || "IMAGE"}=${t.image}`).join(", ")}</span>
            ) : (
              <span className="text-faint">없음</span>
            ),
          ],
          ["env", "환경 변수", envSummary],
          ...(source === "git" ? ([["vars", "플레이북 변수", varsSummary]] as [JobStepId, string, React.ReactNode][]) : []),
          ["access", "설정", `${editorsSummary} · ${safetySummary}${usedRepos.length ? ` · 빌드 레포 ${usedRepos.map((r) => r.url.trim()).join(", ")}` : ""}`],
          [
            "links",
            "도메인",
            sites.some((x) => x.domain.trim()) ? (
              <span className="font-mono text-[12.5px] break-all">
                {sites.filter((x) => x.domain.trim()).map((x) => `${siteDomain(x.domain) ?? x.domain} → ${x.target.trim()}`).join(", ")}
              </span>
            ) : (
              <span className="text-faint">없음</span>
            ),
          ],
          [
            "links",
            "링크",
            links.some((l) => l.url.trim()) ? (
              <span className="font-mono text-[12.5px] break-all">{links.filter((l) => l.url.trim()).map((l) => linkUrl(l.url) ?? l.url).join(", ")}</span>
            ) : (
              <span className="text-faint">없음</span>
            ),
          ],
        ];
        return (
          <Field label="확인">
            <div className="flex flex-col rounded-lg border border-line divide-y divide-line">
              {rows.map(([id, label, value]) => (
                <div key={label} className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-[112px_minmax(0,1fr)_auto] gap-x-3 gap-y-0.5 items-center px-3.5 py-2.5 text-[13px]">
                  <span className="text-muted text-[12.5px]">{label}</span>
                  <span className="min-w-0">{value}</span>
                  {editing && (
                    <Button size="sm" variant="ghost" className="justify-self-start sm:justify-self-end -ml-2.5 sm:ml-0" onClick={() => goto(flow.findIndex((s) => s.id === id))}>
                      고치기
                    </Button>
                  )}
                </div>
              ))}
            </div>
          </Field>
        );
      }
    }
  };

  const backTo = (editing || copying) && job ? `/jobs/${job.id}` : "/jobs";
  return (
    <>
      <EditorBack to={backTo} label={(editing || copying) && job ? job.name : "배포 작업"} />
      <PageHeader
        title={editing ? "배포 작업 편집" : copying ? "배포 작업 복제" : "새 배포 작업"}
        desc={editing ? job.name : copying ? `${job.name}에서 복제 · 이름과 배포 대상을 확인해 주세요` : undefined}
      >
        <Button size="sm" variant={guide ? "default" : "ghost"} icon="wand" aria-pressed={guide} title="배포를 도와드릴까요?" onClick={() => setGuide((g) => !g)}>
          배포를 도와드릴까요?
        </Button>
      </PageHeader>
      {/* no overflow-hidden here: the footer sticks to the bottom of the window */}
      <div className="bg-surface rounded-xl shadow-soft min-w-0 flex flex-col">
        <div className="pt-4">
          <StepIndex steps={flow} mode={editing ? "edit" : "new"} cur={cur} reached={reached} skipped={skipped} onPick={editing ? goto : pick} />
        </div>
        <form id="jobForm" onSubmit={submit} noValidate>
          <div
            ref={bodyRef}
            onMouseDown={(e) => {
              if (!(e.target as HTMLElement).closest("[data-tip]")) setTip(null);
            }}
            onFocusCapture={(e) => {
              const t = (e.target as HTMLElement).closest<HTMLElement>("[data-tip]")?.dataset.tip as TipId | undefined;
              if (t) setTip(t);
            }}
            className="modal-body px-5 md:px-8 pt-5 pb-8 flex flex-col gap-5 min-h-[min(520px,60vh)]"
          >
            <GuideContext.Provider value={guideState}>
              <div key={step} className="flex flex-col gap-5 animate-fade">
                {renderStep()}
              </div>
            </GuideContext.Provider>
          </div>
        </form>
        <div className="sticky bottom-0 z-10 rounded-b-xl overflow-hidden">
          <ModalFoot between>
            <Button variant="ghost" onClick={() => askLeave(onClose)}>
              취소
            </Button>
            <span className="flex items-center gap-2 flex-wrap justify-end">
              <Button onClick={() => goto(cur - 1)} disabled={cur === 0}>
                이전
              </Button>
              {editing ? (
                <>
                  <Button onClick={next} disabled={last}>
                    다음
                  </Button>
                  <Button variant="primary" type="submit" form="jobForm" disabled={busy}>
                    {busy ? "저장하는 중…" : "저장"}
                  </Button>
                </>
              ) : (
                <>
                  {skipLabel && (
                    <Button variant="ghost" icon="skip" onClick={skip}>
                      {skipLabel}
                    </Button>
                  )}
                  <Button variant="primary" type="submit" form="jobForm" disabled={busy}>
                    {last ? (busy ? "만드는 중…" : "만들기") : "다음"}
                  </Button>
                </>
              )}
            </span>
          </ModalFoot>
        </div>
      </div>
    </>
  );
}

function ScriptGuideModal({ guide, onUse, onClose }: { guide: ScriptGuide; onUse: (g: ScriptGuide) => void; onClose: () => void }) {
  const { toast } = useApp();
  const script = guide.steps.map((st, i) => `# ${i + 1}. ${st.name}\n${st.run}`).join("\n\n");
  const block = (label: string, text: string) => (
    <Field
      label={label}
      right={
        <Button size="sm" variant="ghost" icon="copy" onClick={() => copyText(text, toast)}>
          복사
        </Button>
      }
    >
      <pre className="m-0 max-h-[260px] overflow-auto scroll-soft rounded-lg bg-surface-2 border border-line p-3 font-mono text-[12px] leading-relaxed">{text}</pre>
    </Field>
  );
  return (
    <>
      <ModalHead title={guide.title} sub="예시" onClose={onClose} />
      <ModalBody>
        <p className="m-0 text-[13px]">{guide.intro}</p>
        <ul className="m-0 pl-5 text-[12.5px] text-muted flex flex-col gap-1">
          {guide.notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
        {guide.file && block(guide.file.path, guide.file.content)}
        {block(`스크립트 · ${guide.steps.length}단계`, script)}
      </ModalBody>
      <ModalFoot>
        <Button variant="ghost" onClick={onClose}>
          닫기
        </Button>
        <Button
          variant="primary"
          onClick={() => {
            onUse(guide);
            onClose();
          }}
        >
          이 예시로 채우기
        </Button>
      </ModalFoot>
    </>
  );
}

/** 목차: step numbers and titles in a row, all clickable. Edit: every step is done. New job: going forward checks the steps in between. */
function StepIndex({ steps, mode, cur, reached, skipped, onPick }: { steps: typeof JOB_STEPS; mode: Mode; cur: number; reached: number; skipped: JobStepId[]; onPick: (i: number) => void }) {
  return (
    <nav aria-label="단계" className="flex-none px-5 pb-3 border-b border-line overflow-x-auto scroll-soft">
      <ol className="flex items-center gap-1.5 min-w-max sm:min-w-0">
        {steps.map((s, i) => {
          const now = i === cur;
          const wasSkipped = mode !== "edit" && skipped.includes(s.id) && !now;
          const done = mode === "edit" || ((i < cur || i < reached) && !now && !wasSkipped);
          const mark = wasSkipped ? "–" : done ? <Icon name="check" className="size-3" strokeWidth={2.6} /> : i + 1;
          const inner = (
            <>
              <span
                className={cx(
                  "grid place-items-center size-5 rounded-full text-[11px] font-semibold flex-none tabular-nums transition-colors",
                  now ? "bg-primary text-primary-fg" : done ? "bg-accent-soft text-accent" : "bg-hover text-faint",
                )}
              >
                {mark}
              </span>
              <span className={cx("text-[12px] whitespace-nowrap", now ? "font-semibold text-fg" : "hidden sm:inline text-muted")}>{s.label}</span>
            </>
          );
          return (
            <li key={s.id} className="flex items-center gap-1.5 flex-none sm:flex-auto sm:last:flex-none" aria-current={now ? "step" : undefined}>
              {!now ? (
                <button type="button" onClick={() => onPick(i)} title={s.label} className="inline-flex items-center gap-1.5 rounded-md px-1 -mx-1 h-6 hover:bg-hover transition-colors">
                  {inner}
                </button>
              ) : (
                <span className="inline-flex items-center gap-1.5" title={s.label}>
                  {inner}
                </span>
              )}
              {i < steps.length - 1 && <span aria-hidden="true" className={cx("h-px w-3 sm:w-auto sm:flex-1 sm:min-w-2", done && !now ? "bg-accent/40" : "bg-line")} />}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

const imageKey = (fi: FileImage) => `${fi.path}:${fi.value}`;

/** 추적하는 이미지 설정: check the `image:` lines that follow a version; 적용 rewrites their tags in the files. */
function TrackImagesModal({
  images,
  fromRepo,
  manyFiles,
  onApply,
  onClose,
}: {
  images: FileImage[];
  fromRepo: boolean;
  manyFiles: boolean;
  onApply: (want: Set<string>) => void;
  onClose: () => void;
}) {
  const [want, setWant] = useState(() => new Set(images.filter((fi) => !fi.fixed).map(imageKey)));
  const flip = (k: string) =>
    setWant((w) => {
      const n = new Set(w);
      if (n.has(k)) n.delete(k);
      else n.add(k);
      return n;
    });
  return (
    <>
      <ModalHead title="추적하는 이미지" sub="새 버전이 오면 자동 배포하고, 실행할 때 버전을 고를 이미지예요." onClose={onClose} />
      <ModalBody>
        {fromRepo ? (
          <Banner tone="info" icon="info" title="저장소의 파일을 그대로 써요">
            추적하려면 저장소에서 태그를 <span className="font-mono">{"${이름_TAG}"}</span>로 바꿔 주세요.
          </Banner>
        ) : (
          <Hint>
            체크한 이미지는 파일의 태그가 <span className="font-mono">{"${이름_TAG}"}</span>로 바뀌고, 체크를 풀면 지금 태그로 고정돼요.
          </Hint>
        )}
        <div className="flex flex-col rounded-lg border border-line divide-y divide-line px-2">
          {images.map((fi) => {
            const k = imageKey(fi);
            return (
              <Check
                key={k}
                checked={want.has(k)}
                onChange={() => !fromRepo && flip(k)}
                title={<span className="font-mono text-[12.5px] break-all">{fi.ref}</span>}
                desc={
                  <>
                    {fi.fixed ? `지금 :${fi.tag ?? "latest"} 고정` : "$" + (fi.tagVar || "IMAGE_TAG")}
                    {manyFiles ? ` · ${fi.path}` : ""}
                  </>
                }
              />
            );
          })}
        </div>
      </ModalBody>
      <ModalFoot>
        <Button variant="ghost" onClick={onClose}>
          {fromRepo ? "닫기" : "취소"}
        </Button>
        {!fromRepo && (
          <Button
            variant="primary"
            onClick={() => {
              onApply(want);
              onClose();
            }}
          >
            적용
          </Button>
        )}
      </ModalFoot>
    </>
  );
}

export function Toggle({ checked, onChange, title, desc, disabled }: { checked: boolean; onChange: (v: boolean) => void; title: string; desc: string; disabled?: boolean }) {
  return (
    <div className="flex items-start gap-3 px-3.5 py-2.5">
      <div className="flex-1 min-w-0 text-[13px]">
        <div className="font-medium">{title}</div>
        <div className="text-[12px] text-muted mt-px">{desc}</div>
      </div>
      <span className="pt-0.5">
        <Switch checked={checked} onChange={onChange} label={title} disabled={disabled} />
      </span>
    </div>
  );
}

/** Ordered SSH script steps: each runs on every target server; a failed server skips its remaining steps. */
function ScriptEditor({ steps, onChange }: { steps: StepDraft[]; onChange: (s: StepDraft[]) => void }) {
  const set = (id: number, patch: Partial<StepDraft>) => onChange(steps.map((st) => (st.id === id ? { ...st, ...patch } : st)));
  const move = (i: number, d: -1 | 1) => {
    const next = [...steps];
    [next[i], next[i + d]] = [next[i + d], next[i]];
    onChange(next);
  };
  const add = () => onChange([...steps, { id: ++stepSeq, name: "", run: "" }]);
  return (
    <div className="flex flex-col gap-2.5 animate-fade">
      {steps.length === 0 && (
        <div className="flex items-center justify-between gap-3 flex-wrap rounded-lg border border-dashed border-line-strong px-3.5 py-3 text-[13px] text-muted">
          아직 단계가 없어요.
          <Button size="sm" onClick={() => onChange(SCRIPT_EXAMPLE.map((st) => ({ ...st, id: ++stepSeq })))}>
            예시로 채우기
          </Button>
        </div>
      )}
      {steps.map((st, i) => (
        <div key={st.id} className="rounded-lg border border-line bg-surface p-2.5 flex flex-col gap-2">
          <div className="flex items-center gap-2">
            <span className="grid place-items-center size-5 rounded-full bg-accent-soft text-accent text-[11px] font-semibold flex-none tabular-nums">{i + 1}</span>
            <Input aria-label={`${i + 1}번째 단계 이름`} placeholder="단계 이름 (예: 이미지 받기)" value={st.name} onChange={(e) => set(st.id, { name: e.target.value })} />
            <Button size="sm" variant="ghost" iconOnly icon="chev" className="rotate-180" aria-label="위로" disabled={i === 0} onClick={() => move(i, -1)} />
            <Button size="sm" variant="ghost" iconOnly icon="chev" aria-label="아래로" disabled={i === steps.length - 1} onClick={() => move(i, 1)} />
            <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label="단계 지우기" onClick={() => onChange(steps.filter((x) => x.id !== st.id))} />
          </div>
          <Textarea
            aria-label={`${i + 1}번째 단계 명령`}
            rows={Math.min(6, Math.max(2, st.run.split("\n").length))}
            className="font-mono text-[12.5px]"
            spellCheck={false}
            placeholder={"docker compose pull"}
            value={st.run}
            onChange={(e) => set(st.id, { run: e.target.value })}
            onKeyDown={indentOnTab}
          />
        </div>
      ))}
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <Button size="sm" icon="plus" onClick={add}>
          단계 추가
        </Button>
        {steps.length > 0 && (
          <Button size="sm" variant="ghost" onClick={() => onChange(SCRIPT_EXAMPLE.map((st) => ({ ...st, id: ++stepSeq })))}>
            예시로 바꾸기
          </Button>
        )}
      </div>
      <Hint>
        단계마다 새 셸이에요(<span className="font-mono">cd</span>가 이어지지 않아요).
      </Hint>
    </div>
  );
}

/**
 * Files uploaded to SERVICE_PATH before the script: write one here, or upload a docker-compose.yaml or a
 * zip (a Kubernetes yaml set, a Makefile...). Opening a file shows the editor (files, content, versions).
 */
function FileBundleField({
  jobId,
  filesVer,
  files,
  update,
  onEnv,
  onDirty,
}: {
  jobId: string | null;
  filesVer: number | null;
  files: BundleFile[];
  update: FileUpdate;
  onEnv: (vars: string[][]) => void;
  onDirty: (dirty: boolean) => void;
}) {
  const { toast, openModal } = useApp();
  const upload = useBundleUpload(update, onEnv);
  const updateRef = useRef(update);
  updateRef.current = update;

  // Editing: the job list only has names and sizes; load the contents once so they can be opened and saved again.
  // The saved contents also mark which files were edited.
  const [saved, setSaved] = useState<Map<string, string> | null>(null);
  useEffect(() => {
    if (!jobId) return;
    api.get<BundleFile[]>(`/jobs/${jobId}/files`).then(
      (full) => {
        setSaved(new Map(full.map((f) => [f.path, f.content ?? ""])));
        if (files.some((f) => f.content === undefined)) updateRef.current((prev) => prev.map((f) => (f.content === undefined ? full.find((x) => x.path === f.path) ?? f : f)));
      },
      () => toast("파일 내용을 불러오지 못했어요", "error"),
    );
  }, [jobId]); // eslint-disable-line react-hooks/exhaustive-deps

  const edit = (start: string | null) => {
    openModal((c) => <FileWorkspaceModal jobId={jobId} initial={files} start={start} update={update} onEnv={onEnv} onClose={c} />, "full");
  };
  const mark = (f: BundleFile) => (!saved ? null : !saved.has(f.path) ? "new" : f.content !== undefined && saved.get(f.path) !== f.content ? "edited" : null);
  const removed = saved ? [...saved.keys()].filter((p) => !files.some((f) => f.path === p)) : [];
  const dirty = removed.length > 0 || files.some((f) => mark(f));
  useEffect(() => onDirty(dirty), [dirty]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <Field
      label={
        <>
          파일 <span className="text-muted font-normal text-[12.5px]">선택</span>
        </>
      }
      right={
        <span className="flex gap-1 flex-wrap">
          <Button size="sm" variant="ghost" icon="upload" disabled={upload.busy} onClick={upload.open}>
            {upload.busy ? "읽는 중…" : "파일 올리기"}
          </Button>
          <Button size="sm" variant="ghost" icon="folder" disabled={upload.busy} onClick={upload.openFolder}>
            폴더 올리기
          </Button>
          <Button size="sm" icon={files.length ? "edit" : "plus"} onClick={() => edit(files.length ? null : NEW_FILE)}>
            {files.length ? "편집기" : "새 파일"}
          </Button>
        </span>
      }
      hint={<>{jobId && filesVer ? `v${filesVer} · ` : ""}<span className="font-mono">$SERVICE_PATH</span>에 올라가요. zip이나 폴더째 올려도 돼요.</>}
    >
      {upload.el}
      {files.length === 0 ? (
        <button
          type="button"
          onClick={() => edit(NEW_FILE)}
          className="rounded-lg border border-dashed border-line-strong px-3.5 py-4 text-[13px] text-muted text-center hover:bg-hover hover:text-fg transition-colors"
        >
          <span className="text-accent font-medium">새 파일</span> 또는 올리기
        </button>
      ) : (
        <div className="flex flex-wrap gap-1.5">
          {files.map((f) => {
            const risky = f.content !== undefined ? riskyIn(f.content).length > 0 : !!f.warnings?.length;
            return (
              <button
                key={f.path}
                type="button"
                onClick={() => edit(f.path)}
                title={[mark(f) === "new" ? "새 파일" : mark(f) === "edited" ? "수정됨" : "", risky ? "서버 권한을 넘기는 설정이 있어요" : ""].filter(Boolean).join(" · ") || "편집기에서 열기"}
                className={cx(
                  "inline-flex items-center gap-1.5 h-7 max-w-full px-2.5 rounded-full border bg-surface text-[12px] font-mono hover:text-accent transition-colors",
                  mark(f) === "edited" ? "border-[var(--mark)]" : mark(f) === "new" ? "border-ok" : "border-line hover:border-accent/40",
                )}
              >
                <Icon name="file" className="size-3 text-faint flex-none" />
                <span className="truncate">{f.path}</span>
                {risky && <span className="size-1.5 rounded-full bg-warn flex-none" />}
              </button>
            );
          })}
          {removed.map((p) => (
            <span key={p} className="inline-flex items-center gap-1.5 h-7 max-w-full px-2.5 rounded-full border border-dashed border-line text-[12px] font-mono text-faint" title="저장하면 제거돼요">
              <span className="truncate line-through">{p}</span>
            </span>
          ))}
        </div>
      )}
      {upload.dropped.length > 0 && <Hint>빠진 파일: {upload.dropped.map((d) => `${d.path} (${d.reason})`).join(", ")}</Hint>}
    </Field>
  );
}

/** Tracked images. VAR -> $VAR_TAG, $VAR_IMAGE; an empty name is the main image -> $IMAGE_TAG, $IMAGE. */
function ExtraImagesEditor({ items, onChange, mainLocked }: { items: ExtraDraft[]; onChange: (x: ExtraDraft[]) => void; mainLocked?: boolean }) {
  const set = (id: number, patch: Partial<ExtraDraft>) => onChange(items.map((x) => (x.id === id ? { ...x, ...patch } : x)));
  const cols = "grid grid-cols-[minmax(0,1fr)_150px_auto] gap-2";
  const hasMain = items.some((x) => x.var === "");
  // With the built-in playbook the first image is the one it runs: its variable name stays empty.
  const locked = (x: ExtraDraft, i: number) => !!mainLocked && i === 0 && x.var === "";
  return (
    <div className="flex flex-col gap-2">
      {items.length > 0 && (
        <div className={cx(cols, "text-[12px] font-medium text-muted")}>
          <span>이미지</span>
          <span>변수 이름</span>
          <span className="w-7" />
        </div>
      )}
      {items.map((x, i) => (
        <div key={x.id} className="flex flex-col gap-1">
          <div className={cx(cols, "items-center")}>
            <Input
              mono
              aria-label="이미지"
              placeholder="ghcr.io/acme/backend:v1.2.0"
              value={x.image}
              onChange={(e) => set(x.id, { image: e.target.value, ...(x.auto && !locked(x, i) ? { var: varFromImage(e.target.value) } : {}) })}
            />
            <Input
              mono
              aria-label="변수 이름"
              placeholder="IMAGE"
              disabled={locked(x, i)}
              value={x.var}
              onChange={(e) => set(x.id, { var: e.target.value.toUpperCase(), auto: false })}
            />
            <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label="이미지 빼기" onClick={() => onChange(items.filter((y) => y.id !== x.id))} />
          </div>
          <span className="text-[11.5px] text-faint font-mono">
            ${x.var || "IMAGE"}_TAG · ${x.var || "IMAGE"}
            {x.var ? "_IMAGE" : ""}
          </span>
        </div>
      ))}
      <div>
        <Button size="sm" icon="plus" onClick={() => onChange([...items, { id: ++stepSeq, image: "", var: "", auto: hasMain || items.length > 0 }])}>
          이미지 더하기
        </Button>
      </div>
    </div>
  );
}

/** Playbook variable rows: name and value. Secret values are typed into password inputs and never shown again. */
function VarRows({ items, onChange, addLabel, secret }: { items: VarDraft[]; onChange: (x: VarDraft[]) => void; addLabel: string; secret?: boolean }) {
  const set = (id: number, patch: Partial<VarDraft>) => onChange(items.map((x) => (x.id === id ? { ...x, ...patch } : x)));
  const cols = "grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_auto] gap-2";
  return (
    <div className="flex flex-col gap-2">
      {items.length > 0 && (
        <div className={cx(cols, "text-[12px] font-medium text-muted")}>
          <span>이름</span>
          <span>값</span>
          <span className="w-7" />
        </div>
      )}
      {items.map((x) => (
        <div key={x.id} className={cx(cols, "items-center")}>
          <Input
            mono
            aria-label="변수 이름"
            placeholder={secret ? "db_password" : "app_port"}
            spellCheck={false}
            autoComplete="off"
            value={x.name}
            onChange={(e) => set(x.id, { name: e.target.value })}
          />
          {secret ? (
            <Input mono type="password" autoComplete="off" aria-label={`${x.name || "비밀 변수"} 값`} placeholder="값" value={x.value} onChange={(e) => set(x.id, { value: e.target.value })} />
          ) : (
            <Input mono aria-label={`${x.name || "변수"} 값`} placeholder="8080" spellCheck={false} autoComplete="off" value={x.value} onChange={(e) => set(x.id, { value: e.target.value })} />
          )}
          <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label="변수 빼기" onClick={() => onChange(items.filter((y) => y.id !== x.id))} />
        </div>
      ))}
      <div>
        <Button size="sm" icon="plus" onClick={() => onChange([...items, { id: ++stepSeq, name: "", value: "" }])}>
          {addLabel}
        </Button>
      </div>
    </div>
  );
}

const HOOK_PRESETS: { value: string; label: string }[] = [
  { value: "v", label: "v로 시작 · v1.2.0, v2026.11.08-1" },
  { value: "date", label: "날짜 · 2026.11.08-1, v2026.11.08-1" },
  { value: "any", label: "latest 빼고 전부" },
  { value: "re:", label: "직접 입력 (정규식)" },
];

/** Which new tags start an auto-deploy. "re:<regex>" must match the whole tag. */
type LinkDraft = { id: number; name: string; url: string };
type SiteDraft = { id: number; domain: string; target: string };

const SITE_DOMAIN = /^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
const SITE_TARGET = /^(?:[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?:)?(?:[1-9]\d{0,3}|[1-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])$/;

/** A domain as saved (lower case, no scheme or path); null when it isn't one. */
function siteDomain(text: string): string | null {
  const d = text.trim().toLowerCase().replace(/\.$/, "").replace(/^https?:\/\//, "").split("/")[0];
  return SITE_DOMAIN.test(d) && d.length <= 253 ? d : null;
}

/** An address as saved: https:// added when no scheme is written; null when it isn't an http(s) address. */
export function linkUrl(text: string): string | null {
  const t = text.trim();
  if (!t || /\s/.test(t)) return null;
  if (!t.includes("://") && /^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)/.test(t)) return null; // javascript:, mailto: …
  const full = t.includes("://") ? t : `https://${t}`;
  try {
    const u = new URL(full);
    return u.protocol === "http:" || u.protocol === "https:" ? full : null;
  } catch {
    return null;
  }
}

/** An http(s) address with at least owner/name (the server cuts pages inside the repo and any login). */
function isRepoUrl(text: string): boolean {
  if (!/^https?:\/\/\S+$/.test(text)) return false;
  try {
    return new URL(text).pathname.split("/").filter(Boolean).length >= 2;
  } catch {
    return false;
  }
}

/** The images a row builds: the picked ones the job still has; a job's only image needs no picking. */
function pickedImages(r: BuildRepoDraft, choices: ImageChoice[]): string[] {
  const refs = [...new Set(choices.map((x) => x.ref))];
  return refs.length === 1 ? refs : refs.filter((ref) => r.images.includes(ref));
}

/** Images whose version comes from the same variable deploy together, so a build has to push all of them. */
function withSameVersion(images: string[], choices: ImageChoice[]): string[] {
  const versions = new Set(choices.filter((x) => x.version !== null && images.includes(x.ref)).map((x) => x.version));
  return [...new Set([...images, ...choices.filter((x) => x.version !== null && versions.has(x.version)).map((x) => x.ref)])];
}

/** Build repos: address, branch, the images it builds and what deploys them. */
function BuildRepoRows({ items, choices, onChange, disabled }: { items: BuildRepoDraft[]; choices: ImageChoice[]; onChange: (x: BuildRepoDraft[]) => void; disabled?: boolean }) {
  const set = (id: number, patch: Partial<BuildRepoDraft>) => onChange(items.map((x) => (x.id === id ? { ...x, ...patch } : x)));
  const refs = [...new Set(choices.map((x) => x.ref))];
  // Repos the webhook has reported, so nobody has to look an address up.
  const seen = useApi<string[]>(disabled ? null : "/integrations/repos").data ?? [];
  const listId = useId();
  const toggle = (r: BuildRepoDraft, ref: string) => {
    const picked = pickedImages(r, choices);
    const group = r.on === "build" ? withSameVersion([ref], choices) : [ref];
    set(r.id, { images: picked.includes(ref) ? picked.filter((x) => !group.includes(x)) : [...new Set([...picked, ...group])] });
  };
  return (
    <div className="flex flex-col gap-2">
      <datalist id={listId}>
        {seen.map((u) => (
          <option key={u} value={u} />
        ))}
      </datalist>
      {items.map((r) => {
        const picked = pickedImages(r, choices);
        return (
          <div key={r.id} className="flex flex-col gap-2 rounded-lg border border-line p-3">
            {r.check && !picked.length && (
              <div className="text-[12.5px] text-warn">확인 필요: 이 레포가 빌드하는 이미지를 골라 저장하면 자동 배포가 다시 돼요.</div>
            )}
            <div className="flex gap-2">
              <Input
                mono
                className="flex-1 min-w-0"
                aria-label="빌드 레포 주소"
                placeholder="목록에서 고르거나 https:// 주소를 붙여 넣어요"
                list={listId}
                disabled={disabled}
                value={r.url}
                onChange={(e) => set(r.id, { url: e.target.value })}
              />
              {!disabled && (
                <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label="빌드 레포 빼기" onClick={() => onChange(items.filter((x) => x.id !== r.id))} />
              )}
            </div>
            <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 gap-2">
              <Input
                mono
                aria-label="빌드 브랜치"
                placeholder="브랜치 (비우면 전부)"
                disabled={disabled}
                value={r.branch}
                onChange={(e) => set(r.id, { branch: e.target.value })}
              />
              <label
                className="inline-flex items-center gap-1.5 text-[12.5px] text-muted cursor-pointer"
                title="보통은 끄세요. 새 태그 없이 latest만 올리는 레포에서 켜요. 켜면 린트 같은 다른 빌드가 성공해도 배포돼요."
              >
                <input
                  type="checkbox"
                  className="accent-(--accent) size-3.5"
                  disabled={disabled}
                  checked={r.on === "build"}
                  onChange={(e) => {
                    const on = e.target.checked ? "build" : "tag";
                    set(r.id, { on, images: on === "build" ? withSameVersion(picked, choices) : picked });
                  }}
                />
                latest만 올려요 (빌드가 성공할 때마다 배포)
              </label>
            </div>
            {refs.length > 1 && (
              <div role="group" aria-label="이 레포가 빌드하는 이미지" className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[12.5px]">
                <span className="text-muted">빌드하는 이미지</span>
                {refs.map((ref) => (
                  <label key={ref} title={ref} className="inline-flex items-center gap-1.5 font-mono cursor-pointer">
                    <input type="checkbox" className="accent-(--accent) size-3.5" disabled={disabled} checked={picked.includes(ref)} onChange={() => toggle(r, ref)} />
                    {ref.slice(ref.lastIndexOf("/") + 1)}
                  </label>
                ))}
              </div>
            )}
          </div>
        );
      })}
      {!disabled && items.length < 10 && (
        <div>
          <Button size="sm" icon="plus" onClick={() => onChange([...items, { id: ++stepSeq, url: "", branch: "", images: [], on: "tag", check: false }])}>
            빌드 레포 더하기
          </Button>
        </div>
      )}
      {disabled && !items.length && <span className="text-[12.5px] text-muted">없음</span>}
    </div>
  );
}

/** 도메인: the domain and what on the server it goes to. */
function SiteRows({ items, onChange, disabled }: { items: SiteDraft[]; onChange: (x: SiteDraft[]) => void; disabled?: boolean }) {
  const set = (id: number, patch: Partial<SiteDraft>) => onChange(items.map((x) => (x.id === id ? { ...x, ...patch } : x)));
  const cols = "grid grid-cols-[minmax(0,3fr)_minmax(0,2fr)_auto] gap-2";
  return (
    <div className="flex flex-col gap-2">
      {items.length > 0 && (
        <div className={cx(cols, "text-[12px] font-medium text-muted")}>
          <span>도메인</span>
          <span>연결할 대상 (서비스:포트)</span>
          <span className="w-[32px]" />
        </div>
      )}
      {items.map((x) => (
        <div key={x.id} className={cx(cols, "items-center")}>
          <Input mono aria-label="도메인" placeholder="test.domain.com" value={x.domain} disabled={disabled} onChange={(e) => set(x.id, { domain: e.target.value })} />
          <Input mono aria-label="연결할 대상" placeholder="app:3000" value={x.target} disabled={disabled} onChange={(e) => set(x.id, { target: e.target.value })} />
          <span className="inline-flex w-[32px] justify-end">
            {!disabled && <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label="도메인 빼기" onClick={() => onChange(items.filter((y) => y.id !== x.id))} />}
          </span>
        </div>
      ))}
      {disabled && !items.length && <span className="text-[12.5px] text-muted">없음</span>}
      {!disabled && (
        <div>
          <Button size="sm" icon="plus" onClick={() => onChange([...items, { id: ++stepSeq, domain: "", target: "" }])}>
            도메인 더하기
          </Button>
        </div>
      )}
    </div>
  );
}

/** Web links: name (optional, the host when empty) and address. */
function LinkRows({ items, onChange }: { items: LinkDraft[]; onChange: (x: LinkDraft[]) => void }) {
  const set = (id: number, patch: Partial<LinkDraft>) => onChange(items.map((x) => (x.id === id ? { ...x, ...patch } : x)));
  const cols = "grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_auto] gap-2";
  return (
    <div className="flex flex-col gap-2">
      {items.length > 0 && (
        <div className={cx(cols, "text-[12px] font-medium text-muted")}>
          <span>이름</span>
          <span>주소</span>
          <span className="w-[60px]" />
        </div>
      )}
      {items.map((x) => {
        const url = x.url.trim() ? linkUrl(x.url) : "";
        return (
          <div key={x.id} className={cx(cols, "items-center")}>
            <Input aria-label="링크 이름" placeholder="비우면 호스트 이름" value={x.name} onChange={(e) => set(x.id, { name: e.target.value })} />
            <Input mono aria-label="링크 주소" placeholder="https://test.domain.com" value={x.url} onChange={(e) => set(x.id, { url: e.target.value })} />
            <span className="inline-flex w-[60px] justify-end">
              {url ? (
                <a href={url} target="_blank" rel="noreferrer noopener" aria-label="링크 열어 보기" title="새 탭에서 열기" className="inline-grid place-items-center size-7 rounded-md text-muted hover:bg-hover hover:text-fg">
                  <Icon name="external" className="size-3.5" />
                </a>
              ) : null}
              <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label="링크 빼기" onClick={() => onChange(items.filter((y) => y.id !== x.id))} />
            </span>
          </div>
        );
      })}
      <div>
        <Button size="sm" icon="plus" onClick={() => onChange([...items, { id: ++stepSeq, name: "", url: "" }])}>
          링크 더하기
        </Button>
      </div>
    </div>
  );
}

export function HookRulePicker({ value, onChange, disabled }: { value: string; onChange: (v: string) => void; disabled?: boolean }) {
  const custom = value.startsWith("re:");
  return (
    <div className="flex flex-col gap-2 px-3.5 pb-3 -mt-1">
      <Select aria-label="자동 배포 규칙" value={custom ? "re:" : value} disabled={disabled} onChange={(e) => onChange(e.target.value === "re:" ? "re:release-\\d+" : e.target.value)}>
        {HOOK_PRESETS.map((p) => (
          <option key={p.value} value={p.value}>
            {p.label}
          </option>
        ))}
      </Select>
      {custom && (
        <Input mono aria-label="태그 정규식" disabled={disabled} placeholder="release-\\d+" value={value.slice(3)} onChange={(e) => onChange(`re:${e.target.value}`)} />
      )}
    </div>
  );
}
