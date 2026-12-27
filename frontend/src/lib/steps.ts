/** Also in backend/app/ops/failure.py (STEPS). The runner's own step names in plain words. Steps people wrote themselves keep their names. */
const PLAIN: Record<string, string> = {
  준비: "배포 준비",
  "플레이북 가져오기": "배포 방법 가져오기",
  "서버 연결": "서버에 연결",
  "파일 올리기": "배포 파일 보내기",
  ".env 전송": "설정값(.env) 보내기",
  "레지스트리 로그인": "이미지 저장소에 로그인",
  "플레이북 실행": "서버에서 배포 실행",
  "클러스터 연결": "클러스터에 연결",
  "이미지 바꾸기": "새 버전으로 바꾸기",
  "매니페스트 읽기": "설정(yaml) 가져오기",
  "바뀌는 것 확인": "바뀌는 것 미리 확인",
  "적용하기": "클러스터에 적용",
  "롤아웃 지켜보기": "새 버전이 다 뜨는지 확인",
  마무리: "정리하고 마치기",
  "배포 후 확인": "잘 떴는지 확인",
};
export const stepLabel = (name: string) => PLAIN[name] ?? name;

/** "v1.8.3으로", "v1.8.2로": 으로 after a number read with a final consonant, except 1, 7, 8 (ㄹ). */
export const toTag = (tag: string) => `${tag}${/[036]$/.test(tag) ? "으로" : "로"}`;
