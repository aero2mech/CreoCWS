#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <algorithm>
#include <cctype>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <vector>

#include <ProToolkit.h>
#include <ProMdl.h>
#include <ProSolid.h>
#include <ProParameter.h>
#include <ProParamval.h>
#include <ProPDF.h>
#include <ProDrawing.h>
#include <ProAsmcomp.h>
#include <ProFeature.h>
#include <ProFeatType.h>
#include <ProIntf3Dexport.h>
#include <ProUtil.h>
#include <ProWstring.h>

struct XmlParam
{
    std::string name;
    std::string type;
    std::string value;
};

static std::string ToLower(std::string s)
{
    std::transform(s.begin(), s.end(), s.begin(),
        [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return s;
}

static std::string WcharToUtf8(const wchar_t* wstr)
{
    char buf[512];
    ProWstringToString(buf, const_cast<wchar_t*>(wstr));
    return std::string(buf);
}

static std::string ReadManifestValue(const std::string& manifestPath, const std::string& key)
{
    std::ifstream in(manifestPath);
    if (!in.is_open()) return "";
    std::string line;
    std::string prefix = key + "=";
    while (std::getline(in, line))
    {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.rfind(prefix, 0) == 0) return line.substr(prefix.size());
    }
    return "";
}

static bool ReadManifestBool(const std::string& manifestPath, const std::string& key, bool defaultVal)
{
    std::string val = ToLower(ReadManifestValue(manifestPath, key));
    if (val == "1" || val == "true" || val == "yes") return true;
    if (val == "0" || val == "false" || val == "no") return false;
    return defaultVal;
}

std::vector<XmlParam> LoadOrderXml(const std::string& xmlPath)
{
    std::vector<XmlParam> params;
    std::ifstream in(xmlPath);
    if (!in.is_open()) return params;

    std::string line;
    XmlParam current;
    bool inParam = false;

    while (std::getline(in, line))
    {
        if (line.find("<Parameter ") != std::string::npos)
        {
            current = XmlParam();
            inParam = true;
            auto namePos = line.find("Name=\"");
            if (namePos != std::string::npos)
            {
                auto start = namePos + 6;
                auto end = line.find("\"", start);
                if (end != std::string::npos) current.name = line.substr(start, end - start);
            }
            auto typePos = line.find("Type=\"");
            if (typePos != std::string::npos)
            {
                auto start = typePos + 6;
                auto end = line.find("\"", start);
                if (end != std::string::npos) current.type = line.substr(start, end - start);
            }
        }
        else if (inParam && line.find("<Value>") != std::string::npos)
        {
            auto start = line.find("<Value>") + 7;
            auto end = line.find("</Value>", start);
            if (end != std::string::npos) current.value = line.substr(start, end - start);
        }
        else if (inParam && line.find("</Parameter>") != std::string::npos)
        {
            if (!current.name.empty()) params.push_back(current);
            inParam = false;
        }
    }
    return params;
}

static void ApplyXmlParameters(ProMdl mdl, const std::vector<XmlParam>& params)
{
    ProModelitem mdlItem;
    ProMdlToModelitem(mdl, &mdlItem);

    for (const auto& p : params)
    {
        ProName wName;
        ProStringToWstring(wName, const_cast<char*>(p.name.c_str()));

        ProParameter param;
        if (ProParameterInit(&mdlItem, wName, &param) != PRO_TK_NO_ERROR)
            continue;

        ProParamvalue pval;
        if (p.type == "REAL" || p.type == "FLOAT")
        {
            pval.type = PRO_PARAM_DOUBLE;
            pval.value.d_val = std::stod(p.value);
        }
        else if (p.type == "INTEGER")
        {
            pval.type = PRO_PARAM_INTEGER;
            pval.value.i_val = std::stoi(p.value);
        }
        else
        {
            pval.type = PRO_PARAM_STRING;
            ProStringToWstring(pval.value.s_val, const_cast<char*>(p.value.c_str()));
        }
        ProParameterValueWithUnitsSet(&param, &pval, nullptr);
    }
}

static ProError BomCompVisitAction(ProFeature* feat, ProError status, ProAppData app_data)
{
    ProFeattype ftype;
    if (ProFeatureTypeGet(feat, &ftype) != PRO_TK_NO_ERROR || ftype != PRO_FEAT_COMPONENT)
        return PRO_TK_NO_ERROR;

    ProMdl compMdl = nullptr;
    if (ProAsmcompMdlGet(feat, &compMdl) != PRO_TK_NO_ERROR || compMdl == nullptr)
        return PRO_TK_NO_ERROR;

    ProName wName;
    ProMdlNameGet(compMdl, wName);
    auto* counts = static_cast<std::map<std::string, int>*>(app_data);
    (*counts)[WcharToUtf8(wName)]++;
    return PRO_TK_NO_ERROR;
}

static void ExportComponentBom(ProMdl solidMdl, const std::string& outPath)
{
    std::map<std::string, int> counts;
    ProMdlType mdlType;
    if (ProMdlTypeGet(solidMdl, &mdlType) == PRO_TK_NO_ERROR && mdlType == PRO_MDL_ASSEMBLY)
    {
        ProSolidFeatVisit((ProSolid)solidMdl, BomCompVisitAction, nullptr, (ProAppData)&counts);
    }
    else
    {
        ProName wName;
        ProMdlNameGet(solidMdl, wName);
        counts[WcharToUtf8(wName)] = 1;
    }

    std::ofstream bom(outPath);
    bom << "ComponentName,Quantity\n";
    for (const auto& kv : counts)
        bom << kv.first << "," << kv.second << "\n";
}

void ExecuteHeadlessWorkerJob(const char* jobDir)
{
    std::string dir(jobDir);
    std::ofstream log(dir + "\\toolkit_worker.log");

    std::string manifestPath = dir + "\\job_manifest.txt";
    std::string topModelName = ReadManifestValue(manifestPath, "top_model");
    std::string drwName = ReadManifestValue(manifestPath, "mapped_drawing");
    std::string outStem = ReadManifestValue(manifestPath, "output_stem");
    if (outStem.empty()) outStem = "output";

    bool doPdf = ReadManifestBool(manifestPath, "export_pdf", true);
    bool doDxf = ReadManifestBool(manifestPath, "export_dxf", false);
    bool doStep = ReadManifestBool(manifestPath, "export_step", false);
    bool doIges = ReadManifestBool(manifestPath, "export_iges", false);
    bool doBom = ReadManifestBool(manifestPath, "export_bom_csv", true);

    if (topModelName.empty())
    {
        log << "RETRIEVE_FAILED: job_manifest.txt missing top_model\n";
        return;
    }

    ProMdlfileType mdlFileType = (ToLower(topModelName).find(".asm") != std::string::npos)
        ? PRO_MDLFILE_ASSEMBLY : PRO_MDLFILE_PART;

    std::string modelFullPath = dir + "\\" + topModelName;
    ProPath wModelPath;
    ProStringToWstring(wModelPath, const_cast<char*>(modelFullPath.c_str()));

    ProMdl solidMdl = nullptr;
    ProError loadErr = ProMdlFiletypeLoad(wModelPath, mdlFileType, PRO_B_FALSE, &solidMdl);
    if (loadErr != PRO_TK_NO_ERROR || solidMdl == nullptr)
    {
        log << "RETRIEVE_FAILED: could not load " << modelFullPath << " (error " << loadErr << ")\n";
        return;
    }
    log << "RETRIEVE_OK: " << topModelName << "\n";

    // Apply XML parameters & regenerate
    auto xmlParams = LoadOrderXml(dir + "\\order_params.xml");
    ApplyXmlParameters(solidMdl, xmlParams);

    ProError regenErr = ProSolidRegenerate((ProSolid)solidMdl, PRO_REGEN_NO_FLAGS);
    if (regenErr != PRO_TK_NO_ERROR)
    {
        log << "REGEN_FAILED: ProSolidRegenerate returned " << regenErr << "\n";
        return;
    }
    ProMdlSave(solidMdl);
    log << "REGEN_OK\n";

    // Real Assembly BOM CSV
    if (doBom)
    {
        ExportComponentBom(solidMdl, dir + "\\component_bom.csv");
        log << "BOM_EXPORT_OK: component_bom.csv\n";
    }

    // Export STEP (.stp) via Creo 10 ProIntf3DFileWriteWithDefaultProfile (3 args)
    if (doStep)
    {
        std::string stpPath = dir + "\\" + outStem + ".stp";
        ProPath wStpOut;
        ProStringToWstring(wStpOut, const_cast<char*>(stpPath.c_str()));
        ProError stpErr = ProIntf3DFileWriteWithDefaultProfile(
            (ProSolid)solidMdl,
            PRO_INTF_EXPORT_STEP,
            wStpOut
        );
        if (stpErr == PRO_TK_NO_ERROR) log << "STEP_EXPORT_OK: " << outStem << ".stp\n";
        else log << "STEP_EXPORT_FAILED: error " << stpErr << "\n";
    }

    // Export IGES (.igs) via Creo 10 ProIntf3DFileWriteWithDefaultProfile (3 args)
    if (doIges)
    {
        std::string igsPath = dir + "\\" + outStem + ".igs";
        ProPath wIgsOut;
        ProStringToWstring(wIgsOut, const_cast<char*>(igsPath.c_str()));
        ProError igsErr = ProIntf3DFileWriteWithDefaultProfile(
            (ProSolid)solidMdl,
            PRO_INTF_EXPORT_IGES,
            wIgsOut
        );
        if (igsErr == PRO_TK_NO_ERROR) log << "IGES_EXPORT_OK: " << outStem << ".igs\n";
        else log << "IGES_EXPORT_FAILED: error " << igsErr << "\n";
    }

    // Drawing exports: PDF + DXF
    if (!drwName.empty() && (doPdf || doDxf))
    {
        std::string drwFullPath = dir + "\\" + drwName;
        ProPath wDrwPath;
        ProStringToWstring(wDrwPath, const_cast<char*>(drwFullPath.c_str()));

        ProMdl drwMdl = nullptr;
        ProError drwErr = ProMdlFiletypeLoad(wDrwPath, PRO_MDLFILE_DRAWING, PRO_B_FALSE, &drwMdl);
        if (drwErr == PRO_TK_NO_ERROR && drwMdl != nullptr)
        {
            ProMdlDisplay(drwMdl);

            if (doPdf)
            {
                ProPDFOptions pdfOpts = nullptr;
                ProPDFoptionsAlloc(&pdfOpts);
                ProPDFoptionsBoolpropertySet(pdfOpts, PRO_PDFOPT_LAUNCH_VIEWER, PRO_B_FALSE);

                std::string pdfOutPath = dir + "\\" + outStem + ".pdf";
                ProPath wPdfOut;
                ProStringToWstring(wPdfOut, const_cast<char*>(pdfOutPath.c_str()));

                ProError pdfErr = ProPDFExport(drwMdl, wPdfOut, pdfOpts);
                ProPDFoptionsFree(pdfOpts);

                if (pdfErr == PRO_TK_NO_ERROR) log << "PDF_EXPORT_OK: " << outStem << ".pdf\n";
                else log << "PDF_EXPORT_FAILED: error " << pdfErr << "\n";
            }

            if (doDxf)
            {
                std::string dxfOutPath = dir + "\\" + outStem + ".dxf";
                ProPath wDxfOut;
                ProStringToWstring(wDxfOut, const_cast<char*>(dxfOutPath.c_str()));

                Pro2dExportdata exportData = nullptr;
                ProError dxfErr = Pro2dExportdataAlloc(&exportData);
                if (dxfErr == PRO_TK_NO_ERROR && exportData != nullptr)
                {
                    Pro2dExportdataSheetoptionSet(exportData, PRO2DEXPORT_CURRENT_TO_MODEL_SPACE);
                    dxfErr = Pro2dExport(PRO_DXF_FILE, wDxfOut, drwMdl, exportData);
                    Pro2dExportdataFree(exportData);
                }

                if (dxfErr == PRO_TK_NO_ERROR) log << "DXF_EXPORT_OK: " << outStem << ".dxf\n";
                else log << "DXF_EXPORT_FAILED: error " << dxfErr << "\n";
            }
        }
        else
        {
            log << "DRW_LOAD_FAILED: " << drwFullPath << " (error " << drwErr << ")\n";
        }
    }
    else
    {
        log << "NO_DRAWING_SKIPPED\n";
    }
}