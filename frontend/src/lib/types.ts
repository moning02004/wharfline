/** "approval": waiting for an Owner/Admin to approve a protected job; "rejected": they said no;
 *  "queued": waiting for the job's run ahead of it, or for a free slot (WHARFLINE_RUN_CAPACITY), then it starts by itself. */
export type Status = "ok" | "bad" | "run" | "cancel" | "warn" | "approval" | "rejected" | "queued";
export type Role = "Owner" | "Admin" | "Operator" | "Deployer" | "Viewer";

export interface Me {
  name: string;
  role: Role;
  email: string;
  /** Group names */
  groups: string[];
}

/** What still stands between a login and being signed in. */
export type LoginStep = "totp" | "password" | "tfa_setup";

export interface Session {
  loggedIn: boolean;
  me: Me;
  /** Set while a login is half done; `me` is null then. */
  step: LoginStep | null;
  pendingEmail: string | null;
  /** Whether I have 2-step verification on, and how many recovery codes are left. */
  tfa: boolean;
  recoveryCodes: number;
  enforce2fa: boolean;
  /** Sample data is loaded (development), so the login screen lists the sample accounts. */
  sampleData?: boolean;
  sudoUntil: number;
  sudoMinutes: number;
  /** 관리 → 보안 → 서비스 이름: top left and the browser tab. "wharfline" by default. */
  serviceName?: string;
  /** Seconds an auto-deploy waits when the job sets none (WHARFLINE_AUTO_DELAY). */
  autoDelayDefault?: number;
}

/** One signed-in browser of mine. Times are epoch ms. */
export interface DeviceSession {
  id: string;
  agent: string;
  ip: string;
  createdAt: number;
  lastSeen: number;
  current: boolean;
}

/** A container the agent saw running on its server (with the image digest it runs). */
export interface AgentContainer {
  name: string;
  image: string;
  digests: string[];
  state: string;
  project: string;
  dir: string;
  /** From agents that report health */
  restarts?: number;
  health?: "" | "starting" | "healthy" | "unhealthy";
  exitCode?: number;
}

/** The server's own state. known: false for an agent too old to report it. */
export interface AgentHealth {
  known: boolean;
  at?: number | null;
  disk?: { path: string; total: number; free: number }[];
  mem?: { total: number; free: number } | null;
  certs?: { domain: string; from: number; until: number }[];
  /** Not running, but meant to stay */
  stopped?: AgentContainer[];
  /** Containers left out of a report that was too long */
  cut?: number;
  hostKeys?: Record<string, string>;
  hostKeysOk?: Record<string, string>;
  keysChanged?: boolean;
}

/** What a server's Wharfline agent reports. Users and paths are fixed on the server, not in Wharfline. */
export interface AgentInfo {
  version: string | null;
  /** epoch seconds of its last poll */
  seen: number | null;
  hostname?: string | null;
  policy: { users?: string[]; paths?: string[] };
  sudo: Record<string, boolean>;
  containers: AgentContainer[];
  health?: AgentHealth;
}

export interface Host {
  id?: number;
  name: string;
  ip: string;
  port: number;
  user: string;
  group: string;
  hostKey: "ok" | "changed";
  /** Pinned SSH host key, for servers still on SSH */
  fingerprint?: string | null;
  status: "on" | "off" | "pending";
  /** agent: deploys through its agent · pending: waiting for the agent to enroll · ssh: old server, needs converting */
  /** cluster: a workload of a Kubernetes cluster in the place of a server (name: the workload, ip: its kind, group: the namespace) */
  mode?: "agent" | "pending" | "ssh" | "cluster";
  agent?: AgentInfo | null;
  skip?: string;
  /** cluster: ready pods and how many there should be, as last seen; null when not seen yet */
  ready?: number | null;
  want?: number | null;
}

/** What a connection check finds. nodes: null when the login may not list them. */
export interface ClusterFound {
  version: string;
  nodes: number | null;
  nodesReady: number | null;
  /** The login may do anything in the cluster */
  broad?: boolean;
  /** deploy: the login may change workloads there */
  namespaces: { name: string; deploy: boolean }[];
}

/** 리소스 › 클러스터. server and broad only for those who manage clusters; the kubeconfig is never sent. */
export interface Cluster extends ClusterFound {
  id: string;
  name: string;
  env: string;
  server?: string;
  ok: boolean;
  error: string;
  checkedAt: number | null;
  seenAt: number | null;
  jobs: { id: string; name: string }[];
}

export interface KubeTarget {
  cluster: string;
  namespace: string;
  kind: "Deployment" | "StatefulSet";
  name: string;
  container: string;
  /** seconds a rollout may take */
  timeout: number;
  /** "manifest": a deploy applies the yaml in `path` of the job's repo. Absent: only the image changes. */
  mode?: "image" | "manifest";
  path?: string;
}

/** POST /kube-manifests: a repo's folders with Kubernetes yaml, and what one of them holds. */
export interface KubeManifests {
  commit: string;
  folders: string[];
  path: string;
  kustomize: boolean;
  /** Why this folder can't be deployed; empty when it can. */
  error: string;
  objects: { kind: string; name: string }[];
  workloads: KubeWorkload[];
}

/** POST /jobs/{id}/kube-preview: what deploying a version would change. */
export interface KubePreview {
  tag: string;
  ref: string;
  commit: string;
  path: string;
  kustomize: boolean;
  note: string;
  items: { kind: string; name: string; what: "new" | "changed" | "same" | ""; changes: string[]; error: string }[];
}

export interface KubeWorkload {
  kind: KubeTarget["kind"];
  name: string;
  want: number;
  ready: number;
  containers: { name: string; image: string }[];
}

/** GET /jobs/{id}/pods/{pod}/log. note: why there is no text. */
export interface PodLog {
  pod: string;
  container: string;
  containers: { name: string; restarts: number }[];
  previous: boolean;
  text: string;
  note: string;
}

/** GET /jobs/{id}/pods: a Kubernetes job's workload right now. */
export interface PodsNow {
  ok: boolean;
  error: string;
  want: number | null;
  ready: number | null;
  image: string;
  tag: string;
  pods: { name: string; ready: boolean; restarts: number; image: string; node: string; startedAt: string | null; state: string; tone: "ok" | "warn" | "bad" | "neutral"; text: string }[];
}

export interface Inventory {
  id: string;
  name: string;
  key: string;
  /** The server account its jobs run as (each server's agent must allow it) */
  user: string;
  hosts: Host[];
}

export interface ImageTag {
  name: string;
  digest: string;
  pushed: string;
}

/** A variable a playbook reads but never sets: what the playbook form asks for (POST /playbooks/inspect). */
export interface PlayVarInfo {
  name: string;
  required: boolean;
  /** Likely a password, token or key: typed into a hidden field and stored encrypted. */
  secret: boolean;
  /** The playbook's own default (`| default('…')`), used when the field is left empty. */
  default: string | null;
  /** Read as yes/no (`| bool`): shown as a switch. */
  bool: boolean;
  /** From the playbook's comments. */
  desc: string;
  /** The role whose defaults/main.yml gives it a default; null when the playbook itself reads it. */
  role?: string | null;
  /** An imported playbook (import_playbook) whose role gives the default; null for the chosen playbook's own. */
  from?: string | null;
}

export interface PlaybookInfo {
  book: string;
  plays: { name: string; hosts?: string; become?: boolean; import?: string }[];
  vars: PlayVarInfo[];
  /** Variables Wharfline passes by itself (image_ref, env_src…). */
  auto: string[];
  notes: string[];
  /** Files the playbook copies or templates that are not in the upload. */
  warnings: string[];
}

export interface JobPlaybook {
  repo: string;
  /** upload: a playbook uploaded with its files (Job.files), path is the playbook among them. */
  kind: "git" | "local" | "builtin" | "script" | "upload" | "kubernetes";
  url: string;
  branch: string;
  path: string;
}

export interface Job {
  id: string;
  name: string;
  /** Image ref without a tag; null for a job that runs the playbook without an image */
  image: string | null;
  tagNow: string;
  defaultTag: string;
  playbook: JobPlaybook;
  /** SSH script steps when playbook.kind is "script", else null. */
  script: { name: string; run: string }[] | null;
  /** SSH script jobs: the folder on the servers (SERVICE_PATH). */
  servicePath: string | null;
  /** The server account the job runs as; null: the inventory's account. */
  runUser?: string | null;
  /** SSH script jobs: files uploaded to SERVICE_PATH (contents via GET /jobs/{id}/files). */
  files: { path: string; size: number }[];
  /** Current version of the files (each save that changes them makes a new one). */
  filesVer: number | null;
  /** Watched images besides the main one: $VAR_IMAGE, $VAR_TAG, $VAR_IMAGE_REF. */
  extraImages: ExtraImage[];
  /** A file + script job whose files come from a compose file's folder in a Git repo at each deploy. */
  repoSource?: { url: string; branch: string; path: string } | null;
  /** Repo files that changed wait for someone to look at them before they deploy. */
  detectChanges?: boolean;
  /** One tag variable read by different images: each image gets its own version (on for jobs made since). */
  tagPerImage?: boolean;
  /** 빌드 완료 대기 시간 in seconds; null: the server's default (Session.autoDelayDefault). */
  autoDelay?: number | null;
  /** Services of the job's compose / Kubernetes files that run each image, by "<ref>|<variable>" ("" for the main one). */
  imageServices?: Record<string, string[]>;
  /** 배포 방식: servers (compose, scripts, playbooks) or a Kubernetes cluster. */
  deployKind: "compose" | "kubernetes";
  /** Kubernetes jobs: the container whose image a deploy changes. */
  kube: KubeTarget | null;
  inventory: string;
  targets: string[];
  env: string;
  hook: boolean;
  /** Which new tags auto-deploy: "v" | "date" | "any" | "re:<regex>". */
  hookRule: string;
  /** Which Git repo builds which of the job's images. */
  buildRepos?: BuildRepo[];
  /** Web links of the deployed service. */
  links?: JobLink[];
  /** 도메인: routed to the job's app through each server's nginx proxy (/srv/nginx) after a deploy. */
  sites?: JobSite[];
  protected: boolean;
  lock: boolean;
  rollback: boolean;
  /** 자동 배포 held back by a rule (app/ops/hold.py); `hook` stays what the person chose. */
  hookHold?: { paused?: { reason: string; at: number }; blocked?: string[] } | null;
  /** 배포 후 확인; null: off. */
  verify?: JobVerify | null;
  /** Its steps run docker compose; `canDown`: everything can be taken down first. */
  usesCompose?: boolean;
  canDown?: boolean;
  upMode?: UpMode;
  /** The services "some" takes down first. */
  downServices?: string[];
  /** 자동 배포할 서비스: auto deploys start only these; null: all of them. */
  autoServices?: string[] | null;
  /** 올린 뒤 지켜보기 in seconds; 0: off, null: the default. */
  watch?: number | null;
  last: { status: Status; time: string; duration: string; /** epoch seconds the last run ended */ at: number | null; /** the newest run's number, none before the first */ no?: number | null };
  inventoryHostCount: number;
  targetLabel: string;
  targetHosts: Host[];
  groups: Record<string, Host[]>;
  imageTags: ImageTag[];
  latestTag: string | null;
  prevTag: string | null;
  build: Build | null;
  /** Who besides Owner/Admin and the creator may edit: group ids and member emails */
  editors: { groups: string[]; members: string[] };
  /** Email of the member who created the job */
  createdBy: string | null;
  /** Name of who created the job (their email if the account is gone); null when not recorded */
  createdByName: string | null;
  /** Whether the shown member may edit this job */
  canEdit: boolean;
  /** Git playbook jobs: plain playbook variables as [name, value] (empty otherwise). */
  playVars: [string, string][];
  /** Git playbook jobs: names of the secret playbook variables (values are never sent). */
  secretVarNames: string[];
  /** A Docker Compose app: Wharfline writes the script. */
  compose: boolean;
  /** Compose apps from a repo: the file inside it; null when the file was pasted. */
  composePath: string | null;
}

/** 배포 방식 of a docker compose job: replace what changed, or take the picked services or everything down first. */
export type UpMode = "replace" | "some" | "down";

/** One container of a compose job (app/composestate.py). */
export interface ComposeService {
  name: string;
  service: string;
  /** done: ended well by itself; old: not part of this deploy. */
  state: "ok" | "done" | "wait" | "bad" | "old";
  text: string;
  image: string;
  restarts: number;
  health: string;
  startedAt?: number;
  /** Made by the deploy; false: it was there before and is still the same one. */
  fresh?: boolean;
  /** Docker's own words when it could not start. */
  error?: string;
  /** What the health check said last. */
  probe?: string;
  log?: string;
  cut?: boolean;
  /** There is a log, but not for this member. */
  hidden?: boolean;
}
/** GET /runs/{no}/services: each service as the deploy left it. */
export interface RunServices {
  at: number;
  /** The deploy got as far as changing the servers. */
  changed: boolean;
  summary: string;
  servers: { host: string; note: string; services: ComposeService[]; missing: string[] }[];
}

export type JobVerify = { kind: "http"; url: string; status: number; timeout: number } | { kind: "health"; timeout: number };

/** 배포 전 확인 (POST /jobs/{id}/preflight): what a deploy would change and whether it can work. */
export interface PreflightCheck {
  key: string;
  label: string;
  state: "pass" | "warn" | "block";
  reason: string;
  /** What to do about it; "" when it passes. */
  todo: string;
}
export interface Preflight {
  changes: {
    versions: { name: string; var: string; from: string | null; to: string }[];
    servers: string[];
    inventory: string;
    /** A job that deploys to a cluster: where to. Its `servers` is empty. */
    kube: { cluster: string; namespace: string; kind: string; name: string; container: string; /** The folder whose yaml it applies; "" when only the image changes. */ path: string; repo: string } | null;
    env: { state: "none" | "same" | "changed" | "unknown"; text: string; names: string[] };
    also: string[];
    approval: { needed: boolean; protected: boolean; text: string };
    verify: JobVerify | null;
    /** Seconds the containers are watched after going up; 0: not. */
    watch: number;
  };
  checks: PreflightCheck[];
  blocked: boolean;
}

/** 서비스 (GET /services): the jobs that deploy the same thing, one per environment. */
export interface ServiceEnv {
  jobId: string;
  job: string;
  env: string;
  label: string;
  versions: { name: string; tag: string | null }[];
  status: Status;
  at: number | null;
  time: string;
  protected: boolean;
}
export type Promotion = { from: string; to: string; fromEnv: string; toEnv: string; why: string } & (
  | { ok: true; label: string; tag: string; extraTags: Record<string, string>; checkedAt: number | null }
  | { ok: false }
);
export interface Service {
  name: string;
  image: string | null;
  envs: ServiceEnv[];
  promotions: Promotion[];
}

export type GitProvider = "gitea" | "github" | "gitlab";

export interface Build {
  id: number;
  provider: GitProvider;
  repo: string;
  runId: number;
  runNumber: number | null;
  workflow: string;
  title: string;
  status: "queued" | "in_progress" | "success" | "failure" | "cancelled" | "skipped";
  active: boolean;
  branch: string | null;
  sha: string | null;
  url: string | null;
  step: string | null;
  tag: string | null;
  startedAt: number;
  updatedAt: number;
  activeCount?: number; // how many builds of the repo run now (the one shown is the newest started)
  /** GET /builds only: the repo's web page, and the registered images (with their tag) the build pushed. */
  repoUrl?: string | null;
  pushed?: { image: string; tag: string }[];
  /** Next to a job: where the deploy of this successful build is. A build the job already deployed isn't shown at all. */
  deployStage?: "waiting" | "approval" | "deploying" | null;
}

export interface JobSite {
  domain: string;
  target: string; // "app:3000" (service or container : port) or "3000" (the server's own port)
}

export interface JobLink {
  name: string;
  url: string;
}

/** GET /api/jobs/{id}/images: an image the job follows, with the tags collected and its recent builds.
 *  With `repo`, a build repo tied to no image instead (`name` is its owner/name). */
export interface JobImage {
  ref: string;
  name?: string;
  repo?: boolean;
  branch?: string | null;
  var: string; // "" = the main image (IMAGE_TAG)
  tagNow: string;
  literal: string | null; // a tag written in the file: watched, never picked
  linked: boolean; // some build repo of the job builds it
  tags: { name: string; digest: string; pushedAt: number | null; build: Build | null }[];
  builds: Build[];
}

/** A Git repo whose CI builds images of a job. */
export interface BuildRepo {
  /** The pasted address, cut to the repo; "" when only its path is known. */
  url: string;
  /** owner/name, lower case. Builds are matched by it and the host of `url`. */
  repo: string;
  /** Only this branch's builds; null: any. */
  branch: string | null;
  /** Refs of the job's images it builds; empty: the whole job (nothing has a version to pick). */
  images: string[];
  /** "tag": what a build pushed deploys once it succeeds. "build": every successful build deploys (repos that only push :latest). */
  on: "build" | "tag";
  /** Someone has to say which images it builds; auto-deploy waits until then. */
  check: boolean;
}

/** What a deploy would take from the job's repo (POST /jobs/:id/repo-check). */
export interface RepoCheck {
  ref: string;
  commit: string;
  changes: { path: string; status: "added" | "changed" | "removed"; diff: string[]; cut: boolean }[];
  newVars: string[];
  digest: string;
  detect: boolean;
}

export interface ExtraImage {
  ref: string;
  var: string;
  defaultTag: string;
  tagNow: string;
  tags?: string[];
  latestTag?: string | null;
  build?: Build | null;
  /** Watched only (no variable): the tag written in the file. */
  literal?: string | null;
  /** The variable the file reads for the tag when it isn't <var>_TAG (e.g. APP_VERSION). */
  tagVar?: string;
  /** 이미지마다 버전: the variable the file reads, shared with other images; this image's version is <var>_TAG. */
  fileVar?: string;
}

export interface BundleFile {
  path: string;
  size: number;
  content?: string;
  warnings?: string[];
}

export interface Run {
  no: number;
  job: string;
  jobId: string;
  target: string;
  tag: string;
  status: Status;
  extraTags?: Record<string, string>;
  /** Version of the job files this run deployed. */
  filesVer?: number | null;
  /** The CI build whose success started this auto-deploy. */
  buildId?: number | null;
  by: string;
  trigger: string;
  time: string;
  /** epoch seconds the run started (null for old sample runs) */
  at: number | null;
  duration: string;
  steps?: string[];
  /** Email and name of who asked for the run (null for auto-deploy and old runs) */
  requestedBy: string | null;
  requestedByName: string | null;
  /** Who approved or rejected it, and when (ISO time) */
  decidedBy: string | null;
  decidedByName: string | null;
  decidedAt: string | null;
  /** 배포 방식 of a docker compose job in this run; null: no compose, or not recorded. */
  upMode?: UpMode | null;
  downServices?: string[] | null;
  /** 배포할 서비스: the only ones this run started; null: all. */
  onlyServices?: string[] | null;
  /** What started it (null for runs from before this was kept). */
  origin?: "manual" | "auto" | "retry" | "rollback" | null;
  /** Why it failed (app/ops/failure.py) */
  failure?: { kind: "before_change" | "change" | "partial" | "unknown" | "config"; step: string; hosts: string[] } | null;
}

export type RunEvent =
  | { t: "step"; i: number; state: "run" | "ok" | "bad" | "skip"; d?: string }
  | { t: "line"; c: string; text: string; ts: string }
  | { t: "done"; status: Status; duration: string }
  | { t: "cancel" };

export interface RunDetail extends Run {
  live: boolean;
  events: RunEvent[];
  method?: string;
  image?: string;
  inventory?: string;
  build?: Build | null;
  /** A queued run: the job's run it waits for (after), else a free slot out of capacity (WHARFLINE_RUN_CAPACITY). */
  queue?: { after: number | null; capacity: number; playing: number };
}

export interface Registry {
  id: string;
  name: string;
  host: string;
  namespace: string;
  auth: string;
  user: string;
  imageCount: number;
  hasSecret?: boolean;
}

export interface Image {
  ref: string;
  registry: string;
  tags: ImageTag[];
  usedBy: string[];
  /** How each job uses it (registry list only). */
  usage?: ImageUsage[];
}

export interface ImageUsage {
  job: string;
  jobId: string;
  inventory: string;
  targets: string[];
  hook: boolean;
  hookRule: string;
  /** main: the job's image · var: a tag variable in its file · fixed: a version written in its file */
  role: "main" | "var" | "fixed";
  var: string | null;
  tagNow: string | null;
  literal: string | null;
}

export interface Repo {
  id: number;
  name: string;
  kind: "git" | "local" | "builtin";
  url: string;
  branch: string;
  auth: string;
  commit: string;
  usedBy: { job: string; path: string }[];
}

export interface Key {
  id: string;
  kind: "ssh" | "token";
  name: string;
  type: string;
  fingerprint: string;
  createdBy: string;
  createdAt: string;
  lastUsed: string;
  usedCount: number;
  publicKey?: string;
  hasSecret?: boolean;
  /** SSH keys: inventories that connect with this key. */
  inventories?: string[];
  /** One SSH key serves 2+ inventories (e.g. production and staging). */
  sharedAcrossInventories?: boolean;
}

/** GET /keys/{id}/public */
export interface PublicKeyInfo {
  publicKey: string;
  /** The line to put in authorized_keys: with from="…" and forwarding off when addresses are set. */
  authorizedKeysLine: string;
  restricted: boolean;
  accessFrom: string[];
}

export interface EnvSet {
  id: string;
  name: string;
  ver: number;
  updated: string;
  vars: { key: string }[]; // names only; values need /values with a recent sudo
  usedBy: string[];
  /** Whether the viewer may change it (an Operator: only while no hidden job uses it) */
  canEdit: boolean;
  /** Whether the viewer may put it on a job that doesn't use it yet */
  canAttach: boolean;
}

/** /envs/{id}/values: the variables, and the .env as written (comments and blank lines included). */
export interface EnvValues {
  vars: [string, string][];
  text: string;
}

export interface EnvDiff {
  add: string[];
  chg: string[];
  del: string[];
}

export interface EnvHistory {
  name: string;
  ver: number;
  items: { ver: number; updated: string; count: number; current: boolean; prevVer: number | null; diff: EnvDiff | null }[];
}

export interface Activity {
  time: string;
  user: string;
  action: string;
  object: string;
  ip: string;
  result: Status;
}

export interface Login {
  time: string;
  user: string;
  method: string;
  ip: string;
  location: string;
  agent: string;
  result: "ok" | "bad" | "warn";
}

export interface Member {
  name: string;
  email: string;
  role: Role;
  tfa: boolean;
  last: string;
  /** Group ids */
  groups: string[];
  /** Too many failed logins; an Owner's password reset unlocks. */
  locked?: boolean;
  /** Signed in next with a temporary password and must pick a new one. */
  mustChangePassword?: boolean;
}

/** Members of a group see its menus and the builds of its repos. */
export interface Group {
  id: string;
  name: string;
  menus: string[];
  allBuilds: boolean;
  repos: string[];
  /** Member emails */
  members: string[];
}

export interface Policy {
  enforce2fa: boolean;
  sudoMinutes: number;
  session: string;
  lockout: string;
  allowIps: string;
}

export interface Dashboard {
  me: Me;
  stats: {
    today: number;
    todayOk: number;
    todayBad: number;
    successRate: string;
    successDelta: string;
    hostsOnline: number;
    hostsTotal: number;
    avgDuration: string;
  };
  /** What to look at now, most serious first (at most 8; alertsMore counts the rest) */
  alerts: DashboardAlert[];
  alertsMore: number;
  recentRuns: Run[];
  /** Runs waiting for an Owner/Admin to approve, oldest first */
  pendingApprovals: Run[];
  jobs: Job[];
}

/** One item of the dashboard's 알림 card. `run` opens that run's log; `to` is a page to fix it on. */
export interface DashboardAlert {
  /** The last ones are open problems the loop found (app/ops): "host.offline", "deploy.slow", "image.missed", … */
  kind: "hostKey" | "failed" | "approval" | "offline" | "tfa" | `${string}.${string}`;
  tone: "bad" | "warn" | "neutral";
  title: string;
  sub: string;
  run?: number;
  to?: string;
  /** What the AI wrote about it (app/ai/advice.py). */
  ai?: { summary: string; next: string; demo: boolean };
  /** The server it is about: the page lists each server once. */
  hostId?: number | null;
}

/** 관리 › 자동 대응 (app/ops) */
export type OpsMode = "off" | "observe" | "on";
export interface OpsRule {
  key: string;
  group: "notify" | "act";
  title: string;
  desc: string;
  /** The rule with its numbers, in one line. */
  summary: string;
  mode: OpsMode;
  modes: OpsMode[];
  /** Turning it on needs a password check. */
  sudo: boolean;
  /** What to agree to before turning it on. */
  warning?: string;
  /** The jobs it works on (되돌리기: the ones with 실패 시 되돌리기 on). */
  jobs?: { name: string; protected: boolean }[];
  params: { key: string; label: string; value: number; default: number; min: number; max: number; unit: string }[];
  /** How many decisions in the last 7 days, by state. */
  week: Record<string, number>;
  updatedBy: string | null;
  updatedAt: number | null;
}
export interface OpsOverview {
  rules: OpsRule[];
  paused: { by: string; at: number | null; reason: string } | null;
  forcedOff: boolean;
  channels: string[];
  health: { enabled: boolean; ok: boolean; at: number | null; failed: string[] };
}
export interface OpsEvent {
  id: number;
  kind: string;
  severity: "bad" | "warn" | "info";
  state: "watching" | "open" | "resolved";
  title: string;
  text: string;
  jobId: string | null;
  hostId: number | null;
  runNo: number | null;
  openedAt: number | null;
  resolvedAt: number | null;
  mutedUntil: number | null;
}
export interface OpsActionRow {
  id: number;
  rule: string;
  action: "notify" | "retry" | "rollback" | "deploy" | "pause_hook";
  phase?: string | null;
  state: "planned" | "running" | "waiting_approval" | "ok" | "failed" | "unknown" | "skipped" | "observed";
  reason: string;
  /** The conditions it looked at; ok null: it asks a person instead. */
  checks: { label: string; ok: boolean | null; note?: string }[];
  runNo: number | null;
  createdAt: number;
  event: OpsEvent | null;
}
export interface OpsActions {
  items: OpsActionRow[];
  more: boolean;
}

export type NotifyChannel = "ntfy" | "slack" | "discord";
export type NotifyEvent = "ok" | "bad" | "cancel" | "approval";
export type NotifySecretKey = "ntfyToken" | "slackUrl" | "discordUrl";
export interface NotifyConfig {
  baseUrl: string;
  events: Record<NotifyEvent, boolean>;
  autoOnly: boolean;
  ntfy: { on: boolean; server: string; topic: string };
  slack: { on: boolean };
  discord: { on: boolean };
}
export interface NotifySettings extends NotifyConfig {
  secrets: Record<NotifySecretKey, { set: boolean; last4: string }>;
  status: Partial<Record<NotifyChannel, { at: number; ok: boolean; error?: string; errorAt?: number }>>;
}
