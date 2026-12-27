import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

/** Words that people who don't deploy for a living may not know, each in a sentence or two. One place, so a word is explained the same way everywhere. */
export const TERMS = {
  image: ["이미지", "서비스를 실행하는 데 필요한 것을 모두 담아 둔 꾸러미예요. 새 버전을 만들면 이미지가 하나 생기고, 배포는 그 이미지를 서버에 올리는 일이에요."],
  tag: ["태그", "이미지에 붙인 버전 이름이에요. v1.8.2처럼 적어요. latest는 가장 최근에 올라온 버전을 뜻해요."],
  registry: ["레지스트리", "만든 이미지를 모아 두는 저장소예요. 서버는 배포할 때 여기에서 이미지를 받아요."],
  agent: ["에이전트", "서버마다 하나씩 설치해 두는 작은 프로그램이에요. Wharfline이 시킨 배포를 그 서버에서 대신 실행하고 결과를 알려 줘요."],
  inventory: ["인벤토리", "배포할 서버들의 목록이에요. 연습용 서버와 실제 서비스용 서버처럼 용도별로 나눠 둬요."],
  rollback: ["되돌리기", "새 버전에 문제가 있을 때 전에 잘 되던 버전을 다시 올리는 일이에요. 롤백이라고도 해요. 데이터베이스에 저장된 내용은 되돌아가지 않아요."],
  env: ["환경 변수", "비밀번호나 접속 주소처럼 서버마다 다른 설정값이에요. 묶음(세트)으로 저장해 두고, 배포할 때 .env 파일로 서버에 넣어요."],
  playbook: ["플레이북", "서버에서 할 일을 순서대로 적어 둔 파일이에요. Ansible이라는 도구가 읽고 그대로 실행해요."],
  repo: ["레포", "코드나 파일을 버전별로 보관하는 Git 저장소예요. 저장소를 영어로 repository라고 해서 레포라고 불러요."],
  build: ["빌드", "코드를 이미지로 만드는 과정이에요. 보통 코드를 올리면 저절로 시작되고, 끝나면 새 버전이 생겨요."],
  hook: ["자동 배포", "새 버전이 올라오면 사람이 누르지 않아도 배포하는 기능이에요."],
  webhook: ["웹훅", "다른 서비스가 “빌드가 끝났어요” 같은 소식을 Wharfline에 바로 알려 주는 연결이에요."],
  protected: ["운영 보호", "실제 사용자가 쓰는 서비스를 지키는 장치예요. 켜 두면 Owner나 Admin이 승인해야 배포가 시작돼요."],
  trigger: ["시작한 이유", "이 배포가 무엇 때문에 시작됐는지예요. 사람이 눌렀거나, 새 이미지가 올라왔거나, 자동 대응이 시작한 배포일 수 있어요."],
  promote: ["버전 올리기", "앞 환경에서 잘 되는 것을 확인한 버전을, 다시 만들지 않고 그대로 다음 환경에 배포하는 일이에요."],
  staging: ["환경", "같은 서비스를 용도별로 따로 띄워 둔 곳이에요. staging은 미리 확인하는 곳, production은 실제 사용자가 쓰는 곳이에요."],
  verify: ["배포 후 확인", "새 버전을 올린 뒤 서비스가 정말 떴는지 확인하는 단계예요. 정해 둔 시간 안에 정상이 되지 않으면 배포를 실패로 끝내요."],
  upMode: ["배포 방식", "새 버전을 올릴 때 떠 있던 서비스를 어떻게 할지예요. 바뀐 것만 새로 시작하거나, 고른 서비스만 또는 전부를 내렸다가 다시 올릴 수 있어요. 어느 쪽이든 저장된 데이터는 지우지 않아요."],
  service: ["서비스", "한 작업이 함께 띄우는 프로그램 하나하나예요. 화면(fe), 서버(be), 정해진 시각에 도는 일(cron)처럼 나뉘어 있어요."],
  watch: ["올린 뒤 지켜보기", "켜진 것처럼 보이다가 곧 꺼지는 서비스를 잡아내려고, 새 버전을 올린 뒤 잠깐 상태를 지켜보는 일이에요."],
  key: ["키", "서버나 저장소에 들어갈 때 쓰는 열쇠예요. 암호화해서 보관하고, 저장한 뒤에는 화면에 다시 보여 주지 않아요."],
  domain: ["도메인", "사람들이 서비스에 들어올 때 쓰는 주소예요. 예: shop.example.com"],
  cluster: ["클러스터", "여러 서버를 하나로 묶어 쿠버네티스가 관리하는 곳이에요. 어느 서버에서 돌릴지는 쿠버네티스가 알아서 정해요."],
  workload: ["워크로드", "클러스터 안에서 계속 켜 두는 프로그램 하나예요. 같은 프로그램을 여러 개(파드) 띄워 두고, 배포하면 하나씩 새 버전으로 바꿔요."],
  manifest: ["매니페스트", "클러스터에 무엇을 어떻게 띄울지 적어 둔 설정 파일(yaml)이에요. 저장소에 두고, 배포할 때 읽어서 클러스터에 적용해요."],
  disk: ["디스크", "서버의 저장 공간이에요. 가득 차면 새 이미지를 받지 못해서 배포가 실패해요."],
} satisfies Record<string, [string, string]>;
export type TermId = keyof typeof TERMS;

const WIDTH = 290;

/** A word with a dotted underline; pressing it explains it. Not for use inside another button or link. */
export function Term({ k, children }: { k: TermId; children?: ReactNode }) {
  const [at, setAt] = useState<{ left: number; top?: number; bottom?: number } | null>(null);
  const btn = useRef<HTMLButtonElement>(null);
  const box = useRef<HTMLSpanElement>(null);
  const [word, text] = TERMS[k];

  useEffect(() => {
    if (!at) return;
    const close = () => setAt(null);
    const down = (e: MouseEvent) => {
      if (!box.current?.contains(e.target as Node) && !btn.current?.contains(e.target as Node)) close();
    };
    // Before the dialog behind it hears the key: Esc closes only this.
    const key = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      close();
    };
    document.addEventListener("mousedown", down);
    window.addEventListener("keydown", key, true);
    window.addEventListener("scroll", close, true);
    window.addEventListener("resize", close);
    return () => {
      document.removeEventListener("mousedown", down);
      window.removeEventListener("keydown", key, true);
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("resize", close);
    };
  }, [at]);

  const toggle = (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation(); // rows and cards around it are clickable
    if (at) return setAt(null);
    const r = btn.current!.getBoundingClientRect();
    const left = Math.max(12, Math.min(r.left, window.innerWidth - WIDTH - 12));
    setAt(r.bottom + 150 > window.innerHeight ? { left, bottom: window.innerHeight - r.top + 6 } : { left, top: r.bottom + 6 });
  };

  return (
    <>
      <button
        ref={btn}
        type="button"
        aria-expanded={!!at}
        aria-label={`${word} 설명 보기`}
        onClick={toggle}
        className="inline p-0 m-0 bg-transparent border-0 [font:inherit] [letter-spacing:inherit] text-inherit text-left cursor-help underline decoration-dotted decoration-faint decoration-[1.5px] underline-offset-[4px] hover:decoration-accent"
      >
        {children ?? word}
      </button>
      {at &&
        createPortal(
          <span
            ref={box}
            role="note"
            style={{ ...at, width: WIDTH }}
            className="fixed z-[90] block rounded-xl bg-surface shadow-pop px-3.5 py-3 text-[12.5px] leading-relaxed font-normal text-muted animate-fade"
          >
            <b className="block mb-0.5 text-[13px] font-semibold text-fg">{word}</b>
            {text}
          </span>,
          document.body,
        )}
    </>
  );
}
