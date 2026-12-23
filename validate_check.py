import re

def validate_user_input(name: str, age: int, email: str) -> tuple[bool, str]:
    # 1. 빈 값 및 문자열 길이 체크
    if not name or not (2 <= len(name.strip()) <= 20):
        return False, "이름은 2자 이상 20자 이하로 입력해야 합니다."

    # 2. 타입 및 숫자 범위 체크
    if not isinstance(age, int) or not (0 <= age <= 150):
        return False, "나이는 0에서 150 사이의 정수여야 합니다."

    # 3. 정규표현식(Regex)을 이용한 이메일 형식 체크
    email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    if not re.match(email_pattern, email):
        return False, "유효하지 않은 이메일 형식입니다."

    return True, "검증 성공"

# 테스트 실행
is_valid, message = validate_user_input("홍길동", 25, "hong@example.com")
print(f"결과: {is_valid} / 메시지: {message}")  # 결과: True / 메시지: 검증 성공

is_valid, message = validate_user_input("김", -5, "invalid-email")
print(f"결과: {is_valid} / 메시지: {message}")  # 결과: False / 메시지: 이름은 2자 이상 20자 이하로 입력해야 합니다.
