# 충전기 고장 감지 및 알림 시스템 설계

**티켓**: CHRG-1  
**버전**: 1.0 (Draft)  
**작성일**: 2026-09-10  
**목적**: 백엔드 개발 스프린트 입력물

---

## 1. 고장 판단 조건 (AC1)

OCPP 1.6 `StatusNotification` 메시지의 `status` 및 `errorCode` 필드 조합으로 고장을 판단한다.

### 고장으로 판단하는 조건

| 조건 | status | errorCode | 설명 |
|------|--------|-----------|------|
| 하드웨어 오류 | `Faulted` | `ConnectorLockFailure` | 커넥터 잠금 장치 이상 |
| 하드웨어 오류 | `Faulted` | `EVCommunicationError` | 차량 통신 불가 |
| 하드웨어 오류 | `Faulted` | `GroundFailure` | 접지 오류 |
| 하드웨어 오류 | `Faulted` | `HighTemperature` | 온도 초과 |
| 하드웨어 오류 | `Faulted` | `InternalError` | 내부 시스템 오류 |
| 하드웨어 오류 | `Faulted` | `PowerMeterFailure` | 전력 계량기 오류 |
| 통신 단절 | `Unavailable` | `NoError` | Heartbeat 180초 이상 미수신 |
| 비정상 오프라인 | — | — | 마지막 Heartbeat 후 10분 경과, 정상 종료 신호 없음 |

> **제외**: 예약 비가용(`Reserved`), 정상 점검 중(`Unavailable` + 운영자 수동 설정)은 고장으로 처리하지 않는다.

### 판단 시점

- `StatusNotification` 수신 즉시 위 조건 대조
- 통신 단절은 Heartbeat 모니터링 워커가 별도 체크 (60초 주기 폴링)

---

## 2. 알림 대상 및 채널 (AC2)

### 역할별 알림 매트릭스

| 역할 | 대상 | 슬랙 채널 | 이메일 | 비고 |
|------|------|-----------|--------|------|
| 현장 운영자 | 해당 충전소 담당자 | `#alert-field-ops` | ✓ | 1차 수신자 |
| 지역 관리자 | 권역별 담당 매니저 | `#alert-regional` | ✓ | 현장 미응답 15분 후 에스컬레이션 |
| 시스템 관리자 | 인프라팀 | `#alert-infra` | — | `InternalError` / 통신 단절만 수신 |

### 채널 우선순위

```
1차: 슬랙 DM (현장 운영자 개인) + 채널 메시지
2차: 이메일 (슬랙 발송 실패 또는 15분 내 미확인 시)
SMS: 현재 미도입 — 도입 시 1차 채널로 격상 예정
```

### 알림 메시지 포맷 (슬랙)

```
🔴 [고장 감지] 충전기 이상 발생
충전소: 강남구 테헤란로 123 (CS-0042)
충전기: #03 (CID: CHG-0042-03)
오류 코드: HighTemperature
감지 시각: 2026-09-10 14:32:11 KST
→ 확인 후 이 메시지에 스레드로 회신해주세요.
```

---

## 3. 중복 발송 방지 (AC3)

### 문제 상황

같은 충전기에서 `StatusNotification`이 짧은 간격으로 반복 전송될 경우 알림이 중복 발송될 수 있다.

### 방지 로직: 쿨다운 + 상태 잠금

```
1. 고장 감지 시 Redis에 키 생성
   Key: fault:{충전기ID}
   TTL: 30분

2. 동일 충전기에서 추가 고장 신호 수신 시
   → Redis 키 존재하면 알림 발송 SKIP
   → Redis 키 없으면 신규 고장으로 처리 후 알림 발송

3. 복구 신호 수신 시 (status = Available)
   → Redis 키 즉시 삭제
   → 복구 알림 발송 (별도 TTL 없음)
```

### 에스컬레이션 중복 방지

- 에스컬레이션(15분 미응답)도 별도 Redis 키로 관리
- Key: `escalation:{충전기ID}`, TTL: 60분
- 동일 고장 건에 대해 에스컬레이션은 1회만 발송

---

## 4. 상태 전이 흐름 (AC4)

### 상태 정의

| 상태 | 설명 |
|------|------|
| `NORMAL` | 정상 운영 중 |
| `FAULT_DETECTED` | 고장 감지, 알림 발송 완료 |
| `ESCALATED` | 15분 내 미응답, 상위 관리자 알림 발송 |
| `RECOVERING` | 복구 신호 수신 (status = Available) |
| `RESOLVED` | 운영자 확인 완료 또는 자동 복구 확정 |

### 전이 흐름

```
NORMAL
  │
  │  StatusNotification (Faulted/Unavailable)
  ▼
FAULT_DETECTED ──── 15분 내 운영자 미응답 ───► ESCALATED
  │                                               │
  │  status = Available 수신                      │  status = Available 수신
  ▼                                               ▼
RECOVERING ◄──────────────────────────────── RECOVERING
  │
  │  30초 후 재확인, 여전히 Available
  ▼
RESOLVED
```

### 전이 조건 상세

| From | To | 조건 |
|------|----|------|
| `NORMAL` | `FAULT_DETECTED` | 고장 판단 조건 충족 + Redis 키 없음 |
| `FAULT_DETECTED` | `ESCALATED` | 알림 발송 후 15분 내 운영자 스레드 회신 없음 |
| `FAULT_DETECTED` | `RECOVERING` | OCPP status = `Available` 수신 |
| `ESCALATED` | `RECOVERING` | OCPP status = `Available` 수신 |
| `RECOVERING` | `RESOLVED` | 30초 후 재확인 시 `Available` 유지 |
| `RECOVERING` | `FAULT_DETECTED` | 30초 후 재확인 시 다시 `Faulted` |
| `RESOLVED` | `NORMAL` | Redis 키 TTL 만료 또는 즉시 삭제 |
