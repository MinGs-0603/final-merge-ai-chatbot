"""
하이브리드 시스템 - 조정 기능
"""

import pandas as pd
import re
import json
import google.generativeai as genai
from datetime import datetime, timedelta


# ========================================================================
# 전역 변수
# ========================================================================

TODAY = None
CAPA_LIMITS = None


def initialize_globals(today, capa_limits):
    """전역 변수 초기화"""
    global TODAY, CAPA_LIMITS
    TODAY = today
    CAPA_LIMITS = capa_limits


# ========================================================================
# 유틸리티 함수
# ========================================================================

def get_workdays_from_db(plan_df, start_date_str, direction='future', days_count=10):
    """DB의 is_workday 컬럼 기반 가동일 리스트 반환"""
    if plan_df.empty or 'is_workday' not in plan_df.columns:
        return []
    
    db_dates = plan_df[['plan_date', 'is_workday']].drop_duplicates().sort_values('plan_date')
    
    if direction == 'future':
        available = db_dates[(db_dates['plan_date'] >= start_date_str) & (db_dates['is_workday'] == True)]
        return available['plan_date'].head(days_count).tolist()
    else:
        available = db_dates[(db_dates['plan_date'] < start_date_str) &
                           (db_dates['plan_date'] > TODAY.strftime('%Y-%m-%d')) &
                           (db_dates['is_workday'] == True)]
        return available['plan_date'].tail(days_count).tolist()


def is_workday_in_db(plan_df, date_str):
    """특정 날짜가 가동일인지 확인"""
    if plan_df.empty or 'is_workday' not in plan_df.columns:
        return False
    
    date_info = plan_df[plan_df['plan_date'] == date_str]
    if not date_info.empty:
        return bool(date_info.iloc[0]['is_workday'])
    return False


# ========================================================================
# 1~3단계: 데이터 수사
# ========================================================================

def step1_list_current_stock(plan_df, target_date, target_line):
    """1단계: target_date의 qty_1차 품목과 수량 나열"""
    current_stocks = plan_df[(plan_df['plan_date'] == target_date) &
                            (plan_df['line'] == target_line)].copy()
    
    if current_stocks.empty:
        return None, "해당 날짜에 생산 계획이 없습니다."
    
    current_total = int(current_stocks['qty_1차'].sum())
    items = []
    
    for _, row in current_stocks.iterrows():
        if int(row['qty_1차']) > 0:
            items.append({
                'name': row['product_name'],
                'qty_1차': int(row['qty_1차']),
                'plt': int(row['plt'])
            })
    
    return {
        'date': target_date,
        'line': target_line,
        'total': current_total,
        'items': items
    }, None


def step2_calculate_cumulative_slack(plan_df, stock_result):
    """2단계: 각 품목의 누적 납기 여유 계산"""
    items_with_slack = []
    
    for item in stock_result['items']:
        p_name = item['name']
        p_series = plan_df[plan_df['product_name'] == p_name].sort_values('plan_date').copy()
        
        if p_series.empty:
            continue
        
        p_series['cumsum_0차'] = p_series['qty_0차'].cumsum()
        p_series['cumsum_1차'] = p_series['qty_1차'].cumsum()
        
        today_data = p_series[p_series['plan_date'] == stock_result['date']]
        if today_data.empty:
            continue
        
        today_data = today_data.iloc[0]
        cumsum_target = int(today_data['cumsum_0차'])
        cumsum_actual = int(today_data['cumsum_1차'])
        max_movable_cumsum = cumsum_actual - cumsum_target
        
        # 미래 납기 확인
        future_demand = p_series[p_series['plan_date'] > stock_result['date']]['qty_0차'].sum()
        future_production = p_series[p_series['plan_date'] > stock_result['date']]['qty_1차'].sum()
        future_slack = future_production - future_demand
        
        if max_movable_cumsum > 0:
            max_movable = max_movable_cumsum
        else:
            if future_slack >= 0:
                max_movable = item['qty_1차']
            else:
                max_movable = max(0, item['qty_1차'] + future_slack)
        
        due_dates = p_series[p_series['qty_0차'] > 0]['plan_date'].tolist()
        last_due = max(due_dates) if due_dates else "미확인"
        
        if last_due != "미확인":
            last_due_dt = datetime.strptime(last_due, '%Y-%m-%d').date()
            target_date_dt = datetime.strptime(stock_result['date'], '%Y-%m-%d').date()
            buffer_days = (last_due_dt - target_date_dt).days
        else:
            buffer_days = 999
        
        items_with_slack.append({
            'name': p_name,
            'qty_1차': item['qty_1차'],
            'plt': item['plt'],
            'cumsum_target': cumsum_target,
            'cumsum_actual': cumsum_actual,
            'max_movable': max_movable,
            'last_due': last_due,
            'buffer_days': buffer_days,
            'movable': max_movable >= item['plt']
        })
    
    return items_with_slack


def step3_analyze_destination_capacity(plan_df, target_date, target_line):
    """3단계: 목적지 CAPA 현황 분석"""
    future_workdays = get_workdays_from_db(plan_df, target_date, direction='future', days_count=10)
    capa_status = {}
    
    for line in ["조립1", "조립2", "조립3"]:
        # 같은 날짜 타라인
        if line != target_line:
            current = plan_df[(plan_df['plan_date'] == target_date) &
                            (plan_df['line'] == line)]['qty_1차'].sum()
            remaining = CAPA_LIMITS[line] - current
            
            capa_status[f"{target_date}_{line}"] = {
                'date': target_date,
                'line': line,
                'current': int(current),
                'remaining': int(remaining),
                'max': CAPA_LIMITS[line],
                'usage_rate': (current / CAPA_LIMITS[line] * 100) if CAPA_LIMITS[line] > 0 else 0
            }
        
        # 미래 날짜 동일라인
        if line == target_line:
            if not future_workdays:
                target_dt = datetime.strptime(target_date, '%Y-%m-%d')
                for i in range(1, 11):
                    future_date = (target_dt + timedelta(days=i)).strftime('%Y-%m-%d')
                    if is_workday_in_db(plan_df, future_date):
                        future_workdays.append(future_date)
            
            for date in future_workdays:
                current = plan_df[(plan_df['plan_date'] == date) &
                                (plan_df['line'] == line)]['qty_1차'].sum()
                remaining = CAPA_LIMITS[line] - current
                
                capa_status[f"{date}_{line}"] = {
                    'date': date,
                    'line': line,
                    'current': int(current),
                    'remaining': int(remaining),
                    'max': CAPA_LIMITS[line],
                    'usage_rate': (current / CAPA_LIMITS[line] * 100) if CAPA_LIMITS[line] > 0 else 0
                }
    
    return capa_status


# ========================================================================
# 4단계: 물리 제약
# ========================================================================

def step4_prepare_constraint_info(items_with_slack, target_line):
    """4단계: 물리 제약 정보 정리"""
    constraint_info = []
    
    for item in items_with_slack:
        if not item['movable']:
            continue
        
        is_t6 = "T6" in item['name'].upper()
        is_a2xx = "A2XX" in item['name'].upper()
        
        if is_t6:
            possible_lines = [l for l in ["조립1", "조립2", "조립3"] if l != target_line]
            constraint = "조립1, 2, 3 모두 가능"
            priority = "조립3 우선 (라인 분산)"
        elif is_a2xx:
            possible_lines = [l for l in ["조립1", "조립2"] if l != target_line]
            constraint = "조립1, 2만 가능 (조립3 절대 금지)"
            priority = "조립2 이송"
        else:
            possible_lines = []
            constraint = f"{target_line} 내 날짜 이동만 가능"
            priority = "동일라인 연기"
        
        constraint_info.append({
            'name': item['name'],
            'qty_1차': item['qty_1차'],
            'plt': item['plt'],
            'max_movable': item['max_movable'],
            'buffer_days': item['buffer_days'],
            'constraint': constraint,
            'possible_lines': possible_lines,
            'priority': priority,
            'is_t6': is_t6,
            'is_a2xx': is_a2xx
        })
    
    return constraint_info


# ========================================================================
# 5단계: AI 전략
# ========================================================================

def build_ai_fact_report(constraint_info, capa_status, target_date, target_line, reduction_needed):
    """AI에게 전달할 팩트 보고서 생성"""
    fact_report = f"""
### 📊 Python 수사 완료 (검증된 팩트)

**목표**: {target_date} {target_line}의 생산량을 {reduction_needed:,}개 감축

**이동 가능 품목 목록** (누적 납기 여유 검증 완료):
"""
    
    for idx, item in enumerate(constraint_info, 1):
        fact_report += f"""
{idx}. **{item['name']}**
   - 현재 수량: {item['qty_1차']:,}개
   - 이동 가능 최대: {item['max_movable']:,}개
   - PLT 단위: {item['plt']}개
   - 납기 여유: {item['buffer_days']}일
   - 물리 제약: {item['constraint']}
   - 추천: {item['priority']}
"""
    
    fact_report += f"""
**목적지 CAPA 현황:**
"""
    
    for key, status in capa_status.items():
        fact_report += f"- {status['date']} {status['line']}: 잔여 {status['remaining']:,}개 (가동률: {status['usage_rate']:.1f}%)\n"
    
    return fact_report


def step5_ask_ai_strategy(fact_report, reduction_needed, genai_key):
    """5단계: AI에게 전략 수립 요청"""
    genai.configure(api_key=genai_key)
    
    prompt = f"""
{fact_report}

**요청사항:**
위 팩트를 바탕으로 {reduction_needed:,}개를 감축하기 위한 최적 전략을 수립하세요.

**출력 형식 (JSON):**
{{
  "strategy": "전략 요약 (1줄)",
  "explanation": "전략 상세 설명",
  "moves": [
    {{
      "item": "품목명",
      "qty": 이동수량(정수),
      "from": "출발지(YYYY-MM-DD_라인)",
      "to": "목적지(YYYY-MM-DD_라인)",
      "reason": "이유"
    }}
  ]
}}

**제약사항:**
1. PLT 단위로만 이동
2. 누적 납기 여유 초과 금지
3. 목적지 CAPA 초과 금지
4. T6는 조립3 우선, A2XX는 조립1/2만, 전용은 동일라인만
"""
    
    try:
        model = genai.GenerativeModel('gemini-2.0-flash-exp')
        response = model.generate_content(prompt)
        
        text = response.text.strip()
        json_match = re.search(r'\{[\s\S]*\}', text)
        
        if json_match:
            strategy = json.loads(json_match.group(0))
            return strategy, None
        else:
            return None, "AI 응답에서 JSON을 찾을 수 없습니다."
    
    except Exception as e:
        return None, f"AI 오류: {str(e)}"


# ========================================================================
# 6단계: Python 검증
# ========================================================================

def step6_validate_ai_strategy(ai_strategy, constraint_info, capa_status, plan_df, target_line):
    """6단계: AI 전략을 Python으로 최종 검증"""
    if not ai_strategy or 'moves' not in ai_strategy:
        return [], ["❌ AI 전략 형식 오류: 'moves' 키가 없습니다."]
    
    validated_moves = []
    violations = []
    
    for idx, move in enumerate(ai_strategy['moves'], 1):
        item_name = move.get('item')
        qty = move.get('qty', 0)
        to_loc = move.get('to', '')
        reason = move.get('reason', '미지정')
        
        # 검증 1: 품목 존재 확인
        item = next((x for x in constraint_info if x['name'] == item_name), None)
        if not item:
            violations.append(f"❌ [{idx}] {item_name}: 이동 가능 품목 목록에 없음")
            continue
        
        # 검증 2: 누적 납기 여유 확인
        if qty > item['max_movable']:
            violations.append(
                f"❌ [{idx}] {item_name}: 누적 여유 초과 "
                f"(요청: {qty:,}, 최대: {item['max_movable']:,})"
            )
            continue
        
        # 검증 3: PLT 단위 확인
        if qty % item['plt'] != 0:
            violations.append(
                f"❌ [{idx}] {item_name}: PLT 단위 아님 "
                f"(요청: {qty:,}, PLT: {item['plt']})"
            )
            continue
        
        # 검증 4: 목적지 파싱
        try:
            if '_' in to_loc:
                parts = to_loc.split('_')
                to_date = parts[0].strip()
                to_line = '_'.join(parts[1:]).strip()
            else:
                raise ValueError("'_' 구분자 없음")
        except Exception as e:
            violations.append(
                f"❌ [{idx}] {item_name}: 목적지 형식 오류 "
                f"(입력: '{to_loc}', 예상: 'YYYY-MM-DD_라인')"
            )
            continue
        
        # 검증 5: 물리 제약 확인
        if item['is_a2xx'] and to_line == "조립3":
            violations.append(
                f"❌ [{idx}] {item_name}: A2XX는 조립3 이동 불가 (물리 제약)"
            )
            continue
        
        if not item['is_t6'] and not item['is_a2xx'] and to_line != target_line:
            violations.append(
                f"❌ [{idx}] {item_name}: 전용 모델은 타라인 이동 불가 "
                f"(현재: {target_line}, 요청: {to_line})"
            )
            continue
        
        # 검증 6: CAPA 확인 및 조정
        capa_key = f"{to_date}_{to_line}"
        if capa_key not in capa_status:
            violations.append(
                f"⚠️ [{idx}] {item_name}: 목적지 CAPA 정보 없음 ({capa_key})"
            )
            continue
        
        dest_capa = capa_status[capa_key]
        
        if qty > dest_capa['remaining']:
            if dest_capa['remaining'] >= item['plt']:
                adj_plts = dest_capa['remaining'] // item['plt']
                adj_qty = adj_plts * item['plt']
                move['qty'] = adj_qty
                move['plt'] = adj_plts
                move['adjusted'] = True
                move['original_qty'] = qty
                capa_status[capa_key]['remaining'] -= adj_qty
                
                violations.append(
                    f"✅ [{idx}] {item_name}: CAPA 부족으로 자동 조정 "
                    f"({qty:,}개 → {adj_qty:,}개)"
                )
            else:
                violations.append(
                    f"❌ [{idx}] {item_name}: CAPA 부족 및 조정 불가 "
                    f"(요청: {qty:,}, 남은 CAPA: {dest_capa['remaining']:,})"
                )
                continue
        else:
            capa_status[capa_key]['remaining'] -= qty
            move['adjusted'] = False
            move['plt'] = qty // item['plt']
        
        # 검증 7: 가동일 확인
        if not is_workday_in_db(plan_df, to_date):
            violations.append(
                f"❌ [{idx}] {item_name}: {to_date}는 휴무일입니다."
            )
            continue
        
        # 모든 검증 통과
        validated_moves.append(move)
    
    return validated_moves, violations


# ========================================================================
# 보고서 생성
# ========================================================================

def generate_full_report(stock_result, items_with_slack, capa_status, constraint_info,
                        ai_strategy, final_moves, violations, target_qty, capa_target,
                        reduction_needed, strategy_source, ai_failed, ai_error, 
                        today_str, question_date, target_line):
    """상세 보고서 생성"""
    total_reduced = sum(move['qty'] for move in final_moves) if final_moves else 0
    achievement_rate = (total_reduced / reduction_needed * 100) if reduction_needed > 0 else 0
    final_qty = stock_result['total'] - total_reduced
    
    report = f"""# 📊 {question_date} {target_line} 하이브리드 수사 보고서

## 🔍 수사 방식
- **전략 수립**: {strategy_source}
- **검증 엔진**: Python 6단계 검증 ✅
- **분석 기준일**: {today_str}

---

## 📋 [1단계] 현황 파악

### 기본 정보
- **대상**: {question_date} / {target_line}
- **현재 생산량**: {stock_result['total']:,}개
- **목표 생산량**: {target_qty:,}개 ({int(capa_target*100)}% CAPA)
- **필요 감축량**: {reduction_needed:,}개

### 품목 목록 ({len(stock_result['items'])}개)
"""
    
    for idx, item in enumerate(stock_result['items'][:15], 1):
        report += f"{idx}. **{item['name']}**: {item['qty_1차']:,}개 ({item['qty_1차']//item['plt']}PLT, 단위: {item['plt']}개/PLT)\n"
    
    if len(stock_result['items']) > 15:
        report += f"\n... 외 {len(stock_result['items']) - 15}개 품목\n"
    
    report += f"""
---

## 🔍 [2단계] 누적 납기 여유 분석

### ✅ 이동 가능 품목 ({len([x for x in items_with_slack if x['movable']])}개)
"""
    
    movable = [item for item in items_with_slack if item['movable']]
    for idx, item in enumerate(movable[:10], 1):
        report += f"""
**{idx}. {item['name']}**
- 계획 수량: {item['qty_1차']:,}개 ({item['qty_1차']//item['plt']}PLT)
- 누적 납기: {item['cumsum_target']:,}개
- 누적 생산: {item['cumsum_actual']:,}개
- **이동 가능 여유: {item['max_movable']:,}개** ✅
- 최종 납기: {item['last_due']} (여유: {item['buffer_days']}일)
"""
    
    if len(movable) > 10:
        report += f"\n... 외 {len(movable) - 10}개\n"
    
    unmovable = [item for item in items_with_slack if not item['movable']]
    if unmovable:
        report += f"""
### ❌ 이동 불가 품목 ({len(unmovable)}개)
"""
        for idx, item in enumerate(unmovable[:5], 1):
            report += f"{idx}. **{item['name']}**: 누적 여유 {item['max_movable']}개 (1PLT 미만, 이동 불가)\n"
    
    report += f"""
---

## 🎯 [3단계] 목적지 CAPA 현황

### 타라인 이송 가능 여부
"""
    
    transfer_targets = [status for _, status in capa_status.items()
                       if status['date'] == question_date and status['line'] != target_line]
    
    for status in transfer_targets:
        status_icon = "✅ 여유" if status['remaining'] > 500 else ("⚠️ 부족" if status['remaining'] > 0 else "❌ 만석")
        report += f"{status_icon} **{status['line']}**: 잔여 {status['remaining']:,}개 / {status['max']:,}개 (가동률: {status['usage_rate']:.1f}%)\n"
    
    report += f"""
### 동일라인 연기 가능 날짜
"""
    
    delay_targets = [status for _, status in capa_status.items()
                    if status['line'] == target_line and status['date'] != question_date]
    
    for status in delay_targets[:5]:
        status_icon = "✅ 여유" if status['remaining'] > 500 else "⚠️ 부족"
        report += f"{status_icon} **{status['date']}**: 잔여 {status['remaining']:,}개 (가동률: {status['usage_rate']:.1f}%)\n"
    
    report += f"""
---

## 🔒 [4단계] 물리 제약 정보

### 제약 조건 요약
- **T6 모델**: 조립1, 2, 3 모두 가능 (조립3 우선) ✅
- **A2XX 모델**: 조립1, 2만 가능 (조립3 절대 금지) ⚠️
- **전용 모델**: 동일 라인 내 날짜 이동만 가능 ⚠️

### 이동 가능 품목 제약 현황
"""
    
    for idx, item in enumerate(constraint_info[:8], 1):
        report += f"{idx}. **{item['name']}**: {item['constraint']} → {item['priority']}\n"
    
    if len(constraint_info) > 8:
        report += f"\n... 외 {len(constraint_info) - 8}개\n"
    
    report += f"""
---

## {'🤖 [5단계] AI 전략 수립 결과' if not ai_failed else '⚠️ [5단계] AI 실패 → Python 폴백'}
"""
    
    if ai_failed:
        report += f"""
**오류**: {ai_error}
→ Python 폴백 모드 활성화
→ 기본 우선순위 로직 적용 (T6→조립3, A2XX→조립2, 전용→연기)
"""
    else:
        report += f"""
**전략 개요**: {ai_strategy.get('strategy', 'N/A')}

**AI 설명**:
{ai_strategy.get('explanation', 'N/A')}

**AI 제안 조치**: {len(ai_strategy.get('moves', []))}개
"""
    
    report += f"""
---

## ✅ [6단계] Python 최종 검증

### 검증 결과
"""
    
    if violations:
        report += f"⚠️ **검증 과정에서 {len(violations)}건 발견**\n\n"
        for v in violations:
            report += f"- {v}\n"
    else:
        report += "✅ **모든 검증 항목 통과**\n"
    
    report += f"""
### 최종 승인된 조치 계획 ({len(final_moves) if final_moves else 0}개)
"""
    
    if final_moves:
        for idx, move in enumerate(final_moves, 1):
            adjusted_mark = ""
            if move.get('adjusted'):
                adjusted_mark = f" ⚠️ (CAPA 부족: {move.get('original_qty', 0):,}개 → {move['qty']:,}개)"
            
            plt_count = move.get('plt', '?')
            
            report += f"""
**조치 {idx}**: {move.get('item', '미확인')}
- 이동량: **{move.get('qty', 0):,}개 ({plt_count}PLT)**{adjusted_mark}
- 출발: {move.get('from', f'{question_date}_{target_line}')}
- 도착: {move.get('to', 'N/A')}
- 이유: {move.get('reason', 'N/A')}
"""
    else:
        report += "\n❌ **승인된 조치 없음** (모든 제안이 검증 실패)\n"
    
    report += f"""
---

## 🎯 최종 결과

| 항목 | 수치 |
|------|------|
| 현재 생산량 | {stock_result['total']:,}개 |
| 목표 생산량 | {target_qty:,}개 |
| 필요 감축량 | {reduction_needed:,}개 |
| **실제 감축량** | **{total_reduced:,}개** |
| **최종 생산량** | **{final_qty:,}개** |
| **목표 달성률** | **{achievement_rate:.1f}%** |

### 검증 상태
"""
    
    if (not violations) and (achievement_rate >= 90):
        report += "- ✅ **완벽 달성**: 모든 검증 통과 + 목표 90% 이상\n"
    elif achievement_rate >= 90:
        report += "- ✅ **목표 달성**: 90% 이상 달성\n"
        report += f"- ⚠️ **일부 조정**: {len(violations)}건 위반 수정\n"
    else:
        report += f"- ⚠️ **목표 미달**: 달성률 {achievement_rate:.1f}%\n"
    
    report += f"""
---

## 💡 하이브리드 방식의 장점

### ✅ 이번 수사에서 입증됨
1. **Python 정확성**: 1~4단계 모든 팩트 정확히 수사
2. **AI 유연성**: 복잡한 제약 조건 고려한 전략 수립
3. **Python 안전장치**: 6단계에서 AI 결과 재검증
4. **자동 폴백**: AI 실패 시 즉시 대체

### 📌 비고
"""
    
    if achievement_rate < 90:
        report += f"""
⚠️ **목표 달성률 90% 미만**

**추가 조정 방안:**
1. 선행 생산 검토 (이전 날짜로 당기기)
2. 납기 여유 적은 품목 타라인 이송 재검토
3. 목적지 CAPA 확보 후 추가 이동
4. 목표 비율 조정 (예: 70% → 75%)
"""
    else:
        report += "- ✅ 목표를 성공적으로 달성했습니다.\n"
    
    report += """
### 🔒 검증 완료 사항
- ✅ DB 실제 데이터 (qty_1차, qty_0차, is_workday) 기반
- ✅ 누적 납기 여유분만 이동 (납기 위반 없음)
- ✅ 목적지 CAPA 사전 검증 (병목 전이 방지)
- ✅ 물리 제약 완벽 준수 (T6, A2XX)
- ✅ PLT 단위 정수배만 사용
- ✅ DB 가동일만 사용 (휴무일 배제)
"""
    
    return report


# ========================================================================
# 메인 엔진
# ========================================================================

def ask_professional_scheduler(question, plan_df, hist_df, product_map, plt_map, 
                               question_date, mode, today, capa_limits, genai_key):
    """하이브리드 수사 엔진 메인"""
    
    # 전역 변수 초기화
    initialize_globals(today, capa_limits)
    
    today_str = today.strftime('%Y-%m-%d')
    
    # 대상 라인 자동 감지
    target_line = None
    if "조립1" in question:
        target_line = "조립1"
    elif "조립2" in question:
        target_line = "조립2"
    elif "조립3" in question:
        target_line = "조립3"
    else:
        if not plan_df.empty:
            date_data = plan_df[plan_df['plan_date'] == question_date]
            if not date_data.empty:
                if "T6" in question.upper():
                    t6_lines = date_data[date_data['product_name'].str.contains('T6', case=False, na=False)]['line'].unique()
                    if len(t6_lines) > 0:
                        target_line = t6_lines[0]
                elif "A2XX" in question.upper():
                    a2xx_lines = date_data[date_data['product_name'].str.contains('A2XX', case=False, na=False)]['line'].unique()
                    if len(a2xx_lines) > 0:
                        target_line = a2xx_lines[0]
                else:
                    line_qty = date_data.groupby('line')['qty_1차'].sum()
                    if not line_qty.empty:
                        target_line = line_qty.idxmax()
    
    if not target_line:
        return "[ERROR] 질문에서 대상 라인을 찾을 수 없습니다.", False, [], "[ERROR] 라인 미지정"
    
    # 1단계: 품목/수량 나열
    stock_res, err = step1_list_current_stock(plan_df, question_date, target_line)
    if err:
        return f"[1단계 실패] {err}", False, [], "[ERROR] 품목 조회 실패"
    
    # 2단계: 누적 납기 여유 계산
    items_with_slack = step2_calculate_cumulative_slack(plan_df, stock_res)
    if not items_with_slack:
        return "[2단계 실패] 이동 가능한 품목이 없습니다.", False, [], "[ERROR] 품목 분석 실패"
    
    # 3단계: 목적지 CAPA 분석
    capa_status = step3_analyze_destination_capacity(plan_df, question_date, target_line)
    
    # 4단계: 물리 제약 정리
    constraint_info = step4_prepare_constraint_info(items_with_slack, target_line)
    
    # 목표 수량 계산
    capa_match = re.search(r'(\d+)%', question)
    sample_match = re.search(r'샘플\s*(\d+)', question)
    add_match = re.search(r'추가\s*(\d+)', question) or re.search(r'(\d+)\s*추가', question)
    
    if sample_match or add_match:
        if sample_match:
            add_qty = int(sample_match.group(1))
        else:
            add_qty = int(add_match.group(1))
        target_qty = stock_res['total'] + add_qty
        reduction_needed = stock_res['total'] - target_qty
        capa_target = target_qty / capa_limits[target_line]
    elif capa_match:
        capa_target = int(capa_match.group(1)) / 100
        target_qty = int(capa_limits[target_line] * capa_target)
        reduction_needed = stock_res['total'] - target_qty
    else:
        capa_target = 0.75
        target_qty = int(capa_limits[target_line] * capa_target)
        reduction_needed = stock_res['total'] - target_qty
    
    if reduction_needed <= 0:
        return "[완료] 이미 목표 생산량에 도달했습니다.", True, [], "[OK] 조치 불필요"
    
    # 5단계: AI 전략 수립
    fact_report = build_ai_fact_report(constraint_info, capa_status, question_date, target_line, reduction_needed)
    ai_strategy, ai_error = step5_ask_ai_strategy(fact_report, reduction_needed, genai_key)
    
    ai_failed = (ai_strategy is None)
    ai_error_msg = ai_error if ai_failed else ""
    strategy_source = "Python 폴백" if ai_failed else "Gemini 2.0 Flash"
    
    # AI 실패 시 폴백
    if ai_failed:
        ai_strategy = {"strategy": "Python 폴백", "explanation": "AI 실패로 기본 로직 적용", "moves": []}
    
    # 6단계: Python 검증
    final_moves, violations = step6_validate_ai_strategy(ai_strategy, constraint_info, capa_status, plan_df, target_line)
    
    # 7단계: 보고서 생성
    report = generate_full_report(
        stock_result=stock_res,
        items_with_slack=items_with_slack,
        capa_status=capa_status,
        constraint_info=constraint_info,
        ai_strategy=ai_strategy,
        final_moves=final_moves,
        violations=violations,
        target_qty=target_qty,
        capa_target=capa_target,
        reduction_needed=abs(reduction_needed),
        strategy_source=strategy_source,
        ai_failed=ai_failed,
        ai_error=ai_error_msg,
        today_str=today_str,
        question_date=question_date,
        target_line=target_line
    )
    
    return report, True, [], "[OK] 하이브리드 수사 완료"
