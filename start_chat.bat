@echo off
echo ========================================
echo   تشغيل منظومة وكلاء Odoo HR (سِراج)
echo ========================================
echo.

REM [1/3] التحقق من البيئة الافتراضية وتفعيلها
if not exist ".venv\Scripts\activate.bat" goto :missing_venv
call .venv\Scripts\activate.bat
if errorlevel 1 goto :venv_failed
echo [1/3] تم تفعيل البيئة الافتراضية (.venv).
echo.

REM [2/3] فحص نقطة نهاية خادم Ollama وتشغيله عند الحاجة مع مهلة ورفض أخطاء HTTP
if not defined OLLAMA_TAGS_URL set "OLLAMA_TAGS_URL=http://127.0.0.1:11434/api/tags"
echo [2/3] فحص نقطة /api/tags لخادم الذكاء الاصطناعي المحلي (Ollama)...
curl -sf --connect-timeout 2 --max-time 3 "%OLLAMA_TAGS_URL%" >nul 2>&1
if errorlevel 1 goto :ollama_check_fallback
echo   [OK] نقطة /api/tags لخادم Ollama تستجيب (HTTP 200)؛ جاهزية النموذج للاستدلال تُفحص عند الطلب الفعلي
goto :ollama_done

:ollama_check_fallback
if not exist "%~dp0AI\ollama.exe" goto :ollama_missing
echo   - جاري محاولة إطلاق Ollama المحلي في الخلفية...
set "OLLAMA_MODELS=%~dp0AI\models"
start "Ollama Local Service" /min "%~dp0AI\ollama.exe" serve
timeout /t 2 /nobreak >nul
curl -sf --connect-timeout 2 --max-time 3 "%OLLAMA_TAGS_URL%" >nul 2>&1
if errorlevel 1 goto :ollama_unverified
echo   [OK] تم التحقق من استجابة نقطة /api/tags لخادم Ollama (HTTP 200)؛ جاهزية النموذج للاستدلال تُفحص عند الطلب الفعلي
goto :ollama_done

:ollama_unverified
echo   [تنبيه] تم إطلاق Ollama في الخلفية لكن نقطة /api/tags لم تستجب بنجاح حتى الآن
goto :ollama_done

:ollama_missing
echo   [تنبيه] نقطة /api/tags لـ Ollama غير متاحة ولم يتم العثور على AI\ollama.exe؛ متابعة تشغيل FastAPI بدون تشغيل Ollama تلقائياً
goto :ollama_done

:ollama_done
echo.

REM [3/3] تشغيل خادم FastAPI بعامل Uvicorn واحد
echo [3/3] جاري تشغيل خادم FastAPI على http://localhost:8000 بعامل واحد (--workers 1)...
echo.
echo ========================================
echo   إعدادات التشغيل:
echo   - الواجهة والخادم: http://localhost:8000 (مركز العمليات: /dashboard)
echo   - النموذج التشغيلي: Vanilla Agentic AI (Uvicorn --workers 1)
echo ========================================
echo.
echo اضغط Ctrl+C لإيقاف خادم FastAPI (أي نافذة Ollama منفصلة في الخلفية تستمر حتى إغلاقها يدوياً).
echo.

python -m uvicorn web_service:app --host 0.0.0.0 --port 8000 --reload --workers 1
set "UVICORN_EXIT=%errorlevel%"
if not "%UVICORN_EXIT%"=="0" goto :uvicorn_failed
pause
exit /b 0

:uvicorn_failed
echo.
echo [خطأ] توقف خادم FastAPI برمز خروج %UVICORN_EXIT%
pause
exit /b %UVICORN_EXIT%

:missing_venv
echo [خطأ] لم يتم العثور على البيئة الافتراضية .venv
echo يرجى تشغيل: python -m venv .venv
pause
exit /b 1

:venv_failed
echo [خطأ] فشل تفعيل البيئة الافتراضية .venv
pause
exit /b 1
