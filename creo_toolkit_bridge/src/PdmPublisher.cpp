#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <winhttp.h>
#include <cctype>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include <ProToolkit.h>
#include <ProMdl.h>
#include <ProSolid.h>
#include <ProParameter.h>
#include <ProParamval.h>
#include <ProUtil.h>
#include <ProWstring.h>
#include <ProUICmd.h>
#include <ProMessage.h>

#pragma comment(lib, "winhttp.lib")

struct ExtractedAttr
{
    std::string name;
    std::string dataType;
    std::string defaultValue;
};

static std::string WcharToUtf8(const wchar_t* wstr)
{
    char buf[512];
    ProWstringToString(buf, const_cast<wchar_t*>(wstr));
    return std::string(buf);
}

static std::string ToUpperAscii(std::string s)
{
    for (char& c : s)
        c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
    return s;
}

static std::string JsonEscape(const std::string& input)
{
    std::ostringstream out;
    for (char c : input)
    {
        switch (c)
        {
        case '\\': out << "\\\\"; break;
        case '"':  out << "\\\""; break;
        case '\b': out << "\\b";  break;
        case '\f': out << "\\f";  break;
        case '\n': out << "\\n";  break;
        case '\r': out << "\\r";  break;
        case '\t': out << "\\t";  break;
        default:   out << c;      break;
        }
    }
    return out.str();
}

static std::string FindAttrValue(const std::vector<ExtractedAttr>& attrs, const std::string& targetName)
{
    std::string targetUpper = ToUpperAscii(targetName);
    for (const auto& a : attrs)
    {
        if (ToUpperAscii(a.name) == targetUpper)
            return a.defaultValue;
    }
    return "";
}

static std::string DeriveItemTypeFromObjectId(const std::string& objectId)
{
    std::string prefix;
    for (char c : objectId)
    {
        if (std::isalpha(static_cast<unsigned char>(c)))
            prefix.push_back(static_cast<char>(std::toupper(static_cast<unsigned char>(c))));
        else
            break;
    }
    return prefix.empty() ? "GEN" : prefix;
}

static void CopyMatchingDrawingToStage(const std::string& cadModelName, const std::string& stageDir)
{
    char cwd[MAX_PATH];
    if (GetCurrentDirectoryA(MAX_PATH, cwd) == 0)
        return;

    std::string pattern = std::string(cwd) + "\\" + cadModelName + ".drw*";
    WIN32_FIND_DATAA fd;
    HANDLE hFind = FindFirstFileA(pattern.c_str(), &fd);
    if (hFind == INVALID_HANDLE_VALUE)
        return;

    std::string latestFile;
    FILETIME latestTime = { 0, 0 };
    do
    {
        if (!(fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY))
        {
            if (CompareFileTime(&fd.ftLastWriteTime, &latestTime) > 0)
            {
                latestTime = fd.ftLastWriteTime;
                latestFile = fd.cFileName;
            }
        }
    } while (FindNextFileA(hFind, &fd));
    FindClose(hFind);

    if (!latestFile.empty())
    {
        std::string src = std::string(cwd) + "\\" + latestFile;
        std::string dst = stageDir + "\\" + latestFile;
        CopyFileA(src.c_str(), dst.c_str(), FALSE);
    }
}

static ProError ParamCollectAction(ProParameter* param, ProError status, ProAppData app_data)
{
    auto* attrs = static_cast<std::vector<ExtractedAttr>*>(app_data);

    ProBoolean isDesignated = PRO_B_FALSE;
    if (ProParameterDesignationVerify(param, &isDesignated) != PRO_TK_NO_ERROR || isDesignated != PRO_B_TRUE)
        return PRO_TK_NO_ERROR;

    ProParamvalue pval;
    ProUnititem units;
    if (ProParameterValueWithUnitsGet(param, &pval, &units) != PRO_TK_NO_ERROR)
        return PRO_TK_NO_ERROR;

    ExtractedAttr item;
    item.name = WcharToUtf8(param->id);

    switch (pval.type)
    {
    case PRO_PARAM_DOUBLE:
        item.dataType = "FLOAT";
        item.defaultValue = std::to_string(pval.value.d_val);
        break;
    case PRO_PARAM_INTEGER:
        item.dataType = "INTEGER";
        item.defaultValue = std::to_string(pval.value.i_val);
        break;
    case PRO_PARAM_STRING:
        item.dataType = "STRING";
        item.defaultValue = WcharToUtf8(pval.value.s_val);
        break;
    default:
        return PRO_TK_NO_ERROR;
    }

    attrs->push_back(item);
    return PRO_TK_NO_ERROR;
}

static std::string BuildPdmPayloadJson(const std::string& cadModelName, const std::vector<ExtractedAttr>& attrs)
{
    std::string objectId = FindAttrValue(attrs, "OBJECT_ID");
    std::string revision = FindAttrValue(attrs, "REVISION");
    std::string itemType = FindAttrValue(attrs, "ITEM_TYPE");
    std::string shortDesc = FindAttrValue(attrs, "SHORT_DESC");
    std::string longDesc = FindAttrValue(attrs, "LONG_DESC");

    if (objectId.empty())  objectId = cadModelName;
    if (revision.empty())  revision = "A";
    if (itemType.empty())  itemType = DeriveItemTypeFromObjectId(objectId);
    else                   itemType = ToUpperAscii(itemType);
    if (shortDesc.empty()) shortDesc = ToUpperAscii(cadModelName);
    if (longDesc.empty())  longDesc = "Synced directly via Creo 10 Toolkit Bridge";

    std::ostringstream js;
    js << "{"
        << "\"item_number\":\"" << JsonEscape(objectId) << "\","
        << "\"revision\":\"" << JsonEscape(revision) << "\","
        << "\"item_type\":\"" << JsonEscape(itemType) << "\","
        << "\"short_desc\":\"" << JsonEscape(shortDesc) << "\","
        << "\"long_desc\":\"" << JsonEscape(longDesc) << "\","
        << "\"name\":\"" << JsonEscape(shortDesc) << "\","
        << "\"description\":\"" << JsonEscape(longDesc) << "\","
        << "\"lifecycle_state\":\"RELEASED\","
        << "\"attributes\":[";

    for (size_t i = 0; i < attrs.size(); ++i)
    {
        if (i > 0) js << ",";
        js << "{"
            << "\"attr_name\":\"" << JsonEscape(attrs[i].name) << "\","
            << "\"data_type\":\"" << JsonEscape(attrs[i].dataType) << "\","
            << "\"default_value\":\"" << JsonEscape(attrs[i].defaultValue) << "\","
            << "\"required\":true"
            << "}";
    }
    js << "]}";
    return js.str();
}

static std::string HttpPostJson(const std::wstring& host, INTERNET_PORT port, const std::wstring& path, const std::string& jsonBody)
{
    std::string response;
    HINTERNET hSession = WinHttpOpen(L"UniversalCWS_Bridge/1.0", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession) return response;

    HINTERNET hConnect = WinHttpConnect(hSession, host.c_str(), port, 0);
    if (hConnect)
    {
        HINTERNET hRequest = WinHttpOpenRequest(hConnect, L"POST", path.c_str(), NULL, WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, 0);
        if (hRequest)
        {
            const wchar_t* headers = L"Content-Type: application/json\r\n";
            if (WinHttpSendRequest(hRequest, headers, (DWORD)-1, (LPVOID)jsonBody.data(), (DWORD)jsonBody.size(), (DWORD)jsonBody.size(), 0) &&
                WinHttpReceiveResponse(hRequest, NULL))
            {
                DWORD size = 0;
                do {
                    DWORD downloaded = 0;
                    if (!WinHttpQueryDataAvailable(hRequest, &size) || size == 0) break;
                    std::vector<char> buf(size);
                    if (WinHttpReadData(hRequest, buf.data(), size, &downloaded) && downloaded > 0)
                        response.append(buf.data(), downloaded);
                } while (size > 0);
            }
            WinHttpCloseHandle(hRequest);
        }
        WinHttpCloseHandle(hConnect);
    }
    WinHttpCloseHandle(hSession);
    return response;
}

static int ExtractObjectIdFromJson(const std::string& json)
{
    auto pos = json.find("\"id\":");
    if (pos == std::string::npos) return -1;
    pos += 5;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) ++pos;
    return std::atoi(json.c_str() + pos);
}

static bool UploadZipPackageMultipart(int objectId, const std::string& zipPath, const std::string& zipFilename)
{
    std::ifstream f(zipPath, std::ios::binary);
    if (!f.is_open()) return false;
    std::string fileBytes((std::istreambuf_iterator<char>(f)), std::istreambuf_iterator<char>());
    f.close();

    const std::string boundary = "----UniversalCWSBoundary7MA4YWxkTrZu0gW";
    std::string body;
    body += "--" + boundary + "\r\n";
    body += "Content-Disposition: form-data; name=\"file\"; filename=\"" + zipFilename + "\"\r\n";
    body += "Content-Type: application/zip\r\n\r\n";
    body += fileBytes;
    body += "\r\n--" + boundary + "--\r\n";

    std::wstring path = L"/api/pdm/objects/" + std::to_wstring(objectId) + L"/packages";
    std::wstring headers = L"Content-Type: multipart/form-data; boundary=----UniversalCWSBoundary7MA4YWxkTrZu0gW\r\n";

    bool ok = false;
    HINTERNET hSession = WinHttpOpen(L"UniversalCWS_Bridge/1.0", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession) return false;

    HINTERNET hConnect = WinHttpConnect(hSession, L"127.0.0.1", 8001, 0);
    if (hConnect)
    {
        HINTERNET hRequest = WinHttpOpenRequest(hConnect, L"POST", path.c_str(), NULL, WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, 0);
        if (hRequest)
        {
            if (WinHttpSendRequest(hRequest, headers.c_str(), (DWORD)-1, (LPVOID)body.data(), (DWORD)body.size(), (DWORD)body.size(), 0) &&
                WinHttpReceiveResponse(hRequest, NULL))
            {
                DWORD statusCode = 0, len = sizeof(statusCode);
                if (WinHttpQueryHeaders(hRequest, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, NULL, &statusCode, &len, NULL))
                    ok = (statusCode >= 200 && statusCode < 300);
            }
            WinHttpCloseHandle(hRequest);
        }
        WinHttpCloseHandle(hConnect);
    }
    WinHttpCloseHandle(hSession);
    return ok;
}

int OnPublishToPdmClicked(uiCmdCmdId command, uiCmdValue* p_value, void* p_push_command_data)
{
    ProMdl mdl = nullptr;
    if (ProMdlCurrentGet(&mdl) != PRO_TK_NO_ERROR || mdl == nullptr)
        return 0;

    ProName wMdlName;
    ProMdlNameGet(mdl, wMdlName);
    std::string cadModelName = WcharToUtf8(wMdlName);

    ProModelitem mdlItem;
    ProMdlToModelitem(mdl, &mdlItem);

    std::vector<ExtractedAttr> attrs;
    ProParameterVisit(&mdlItem, nullptr, ParamCollectAction, (ProAppData)&attrs);

    std::string packageKey = FindAttrValue(attrs, "OBJECT_ID");
    if (packageKey.empty())
        packageKey = cadModelName;

    std::string payload = BuildPdmPayloadJson(cadModelName, attrs);
    std::string syncResp = HttpPostJson(L"127.0.0.1", 8001, L"/api/pdm/sync-from-creo", payload);
    int objectId = ExtractObjectIdFromJson(syncResp);
    if (objectId <= 0)
        return 0;

    char tempBuf[MAX_PATH];
    GetTempPathA(MAX_PATH, tempBuf);
    std::string stageDir = std::string(tempBuf) + "cws_pkg_" + packageKey;
    std::string zipPath = std::string(tempBuf) + packageKey + "_pkg.zip";

    CreateDirectoryA(stageDir.c_str(), NULL);

    ProPath wStageDir;
    ProStringToWstring(wStageDir, const_cast<char*>(stageDir.c_str()));
    ProMdlnameBackup(mdl, wStageDir);

    // Auto-include matching .drw file from working directory
    CopyMatchingDrawingToStage(cadModelName, stageDir);

    std::string psCmd = "powershell.exe -NoProfile -Command \"Compress-Archive -Path '" + stageDir + "\\*' -DestinationPath '" + zipPath + "' -Force\"";
    system(psCmd.c_str());

    UploadZipPackageMultipart(objectId, zipPath, packageKey + "_pkg.zip");
    return 0;
}