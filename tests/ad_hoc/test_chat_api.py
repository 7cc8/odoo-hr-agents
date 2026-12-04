"""
اختبار تكامل API الشات (Vanilla Agentic AI / FastAPI)
يفصل صراحةً بين رفض الطلب غير المخول ونجاح المحادثة الفعلية،
ويتحقق من HTTP 200 وبنية الاستجابة غير الفارغة دون إخفاء أخطاء الخادم أو المصادقة.
"""
import asyncio
import json
import os
import sys
from typing import Optional

import httpx


async def test_unauthorized_chat_rejected(base_url: str = "http://localhost:8000") -> bool:
    """التحقق من رفض طلب المحادثة غير المخول (بدون X-API-Key) برمز 401 أو 403."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            response = await client.post(
                f"{base_url}/api/chat",
                json={"message": "مرحباً", "thread_id": "unauth_thread_check"},
            )
        except Exception as exc:
            print(f"✗ تعذر فحص رفض الطلب غير المخول: {type(exc).__name__}: {exc}")
            return False

    if response.status_code in (401, 403):
        print(f"✓ رفض الطلب غير المخول بنجاح (HTTP {response.status_code})")
        return True
    print(f"✗ نتيجة غير صحيحة للطلب غير المخول: HTTP {response.status_code}")
    return False


async def test_chat_api(
    base_url: str = "http://localhost:8000",
    api_token: Optional[str] = None,
) -> bool:
    """اختبار نجاح واجهة برمجة المحادثة المخولة والصفحة الرئيسية في FastAPI."""

    print("🧪 اختبار Chat API Integration (Vanilla Agentic AI)\n")
    print("=" * 50)

    failures = []
    token = (api_token if api_token is not None else os.environ.get("WRITE_API_TOKEN", "")).strip()
    headers = {"X-API-Key": token} if token else {}

    async with httpx.AsyncClient(timeout=30.0) as client:

        # Test 1: Status endpoint
        print("\n[1/4] اختبار /api/status...")
        try:
            response = await client.get(f"{base_url}/api/status")
            if response.status_code == 200:
                data = response.json()
                print(f"✓ الحالة: {data.get('status')}")
                print(f"✓ Odoo متصل: {data.get('odoo', {}).get('connected')}")
            else:
                failures.append(f"/api/status returned HTTP {response.status_code}")
                print(f"✗ فشل: {response.status_code}")
        except Exception as e:
            failures.append(f"/api/status error: {type(e).__name__}: {e}")
            print(f"✗ خطأ: {e}")

        # Test 2: Authorized Chat endpoint (must return HTTP 200 with non-empty content)
        print("\n[2/4] اختبار /api/chat...")
        try:
            response = await client.post(
                f"{base_url}/api/chat",
                json={
                    "message": "مرحباً",
                    "thread_id": "test_thread_123",
                },
                headers=headers,
            )
            if response.status_code != 200:
                failures.append(f"/api/chat expected HTTP 200, got HTTP {response.status_code}")
                print(f"✗ فشل المحادثة (HTTP {response.status_code}): {response.text[:200]}")
            else:
                payload = response.json()
                resp_obj = payload.get("response") if isinstance(payload, dict) else None
                content = resp_obj.get("content") if isinstance(resp_obj, dict) else None
                if (
                    isinstance(payload, dict)
                    and payload.get("status") == "success"
                    and isinstance(content, str)
                    and bool(content.strip())
                ):
                    print("✓ استجابة المحادثة صحيحة وغير فارغة (HTTP 200)")
                else:
                    failures.append("/api/chat returned invalid or empty response payload")
                    print(f"✗ بنية أو محتوى استجابة غير صالح: {payload}")
        except httpx.ConnectError:
            failures.append("FastAPI connection error on /api/chat")
            print("✗ خطأ اتصال: FastAPI غير مشغل")
        except Exception as e:
            failures.append(f"/api/chat exception: {type(e).__name__}: {e}")
            print(f"✗ خطأ غير متوقع: {type(e).__name__}: {e}")

        # Test 3: Threads list (must return HTTP 200 list)
        print("\n[3/4] اختبار /api/chat/threads...")
        try:
            response = await client.get(f"{base_url}/api/chat/threads", headers=headers)
            if response.status_code != 200:
                failures.append(f"/api/chat/threads expected HTTP 200, got HTTP {response.status_code}")
                print(f"✗ فشل (HTTP {response.status_code})")
            else:
                threads = response.json()
                if isinstance(threads, list):
                    print(f"✓ عدد المحادثات: {len(threads)}")
                else:
                    failures.append("/api/chat/threads did not return a JSON list")
                    print("✗ /api/chat/threads لم يرجع قائمة")
        except Exception as e:
            failures.append(f"/api/chat/threads error: {type(e).__name__}: {e}")
            print(f"✗ خطأ: {type(e).__name__}: {e}")

        # Test 4: Chat/Cockpit HTML
        print("\n[4/4] اختبار الصفحة الرئيسية /...")
        try:
            response = await client.get(f"{base_url}/")
            if response.status_code == 200:
                html = response.text
                if "سراج" in html and ("Odoo HR" in html or "مركز عمليات" in html):
                    print("✓ واجهة سراج ومركز العمليات موجودة وصحيحة")
                    print(f"✓ حجم HTML: {len(html)} حرف")
                else:
                    failures.append("/ HTML missing expected cockpit markers")
                    print("✗ محتوى الصفحة غير مطابق لواجهة مركز العمليات")
            else:
                failures.append(f"/ returned HTTP {response.status_code}")
                print(f"✗ فشل: {response.status_code}")
        except Exception as e:
            failures.append(f"/ error: {type(e).__name__}: {e}")
            print(f"✗ خطأ: {e}")

    print("\n" + "=" * 50)
    print("\n📝 الخلاصة:")
    if failures:
        for item in failures:
            print(f"   ✗ {item}")
        return False
    print("   ✓ جميع فحوص نقاط نهاية المحادثة والواجهة اجتازت الفحص")
    print("   ℹ️  لتشغيل الخادم: start_chat.bat")
    print("   📖 التوثيق: README.md و docs/RUNTIME_ARCHITECTURE.md")
    print()
    return True


async def test_chat_integration_mock() -> bool:
    """اختبار بنية طلب واستجابة المحادثة لعمارة Vanilla Agentic AI."""

    print("\n🔍 اختبار بنية التكامل...\n")
    print("=" * 50)

    chat_request = {
        "message": "أريد إضافة موظف جديد",
        "thread_id": "thread_1728662400",
        "file_path": None,
    }

    print("\n✓ بنية الطلب:")
    print(json.dumps(chat_request, ensure_ascii=False, indent=2))

    expected_response = {
        "status": "success",
        "thread_id": "thread_1728662400",
        "response": {
            "content": "مرحباً! لإضافة موظف جديد...",
            "provider": "ollama",
        },
        "current_agent": "seraj",
    }

    print("\n✓ بنية الاستجابة المتوقعة:")
    print(json.dumps(expected_response, ensure_ascii=False, indent=2))

    assert "message" in chat_request
    assert expected_response["status"] == "success"
    assert expected_response["response"]["content"].strip()

    print("\n" + "=" * 50)
    print("\n✅ بنية التكامل صحيحة!")
    print()
    return True


if __name__ == "__main__":
    print("\n" + "=" * 50)
    print("  اختبار تكامل Chat API (Vanilla Agentic AI)")
    print("=" * 50 + "\n")

    asyncio.run(test_chat_integration_mock())

    print("\n⚠️  تأكد من تشغيل FastAPI قبل هذا الاختبار:")
    print("   python -m uvicorn web_service:app --port 8000 --workers 1\n")

    try:
        unauth_ok = asyncio.run(test_unauthorized_chat_rejected())
        auth_ok = asyncio.run(test_chat_api())
        sys.exit(0 if (unauth_ok and auth_ok) else 1)
    except KeyboardInterrupt:
        print("\n\n⏸️  تم إيقاف الاختبار")
        sys.exit(130)
    except Exception as e:
        print(f"\n\n❌ خطأ: {e}")
        print("   تأكد من تشغيل: python -m uvicorn web_service:app --port 8000 --workers 1")
        sys.exit(1)
