// 1. Always include Windows & C++ standard headers BEFORE any Creo Toolkit header
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <vector>

// 2. Now include Creo 10 Toolkit headers safely
#include <ProToolkit.h>
#include <ProCore.h>
#include <ProMenuBar.h>
#include <ProUICmd.h>

// Implemented in PdmPublisher.cpp and HeadlessExecutor.cpp
extern int OnPublishToPdmClicked(uiCmdCmdId command, uiCmdValue* p_value, void* p_push_command_data);
extern void ExecuteHeadlessWorkerJob(const char* jobDir);

static uiCmdAccessState AccessAvailable(uiCmdAccessMode access_mode) {
    return ACCESS_AVAILABLE;
}

extern "C" int user_initialize(int argc, char* argv[], char* version, char* build, wchar_t errbuf[80]) {
    const char* workerJobDir = std::getenv("CWS_WORKER_JOB_DIR");

    if (workerJobDir != nullptr && workerJobDir[0] != '\0') {
        // Mode B: Automated CAD Worker (zero trail files)
        ExecuteHeadlessWorkerJob(workerJobDir);
        ProEngineerEnd();
        return 0;
    }

    // Mode A: Interactive Engineer Ribbon / Menu Button
    std::ofstream ulog("H:\\UniversalCWS\\creo_toolkit_bridge\\ui_init.log");

    uiCmdCmdId cmdId;
    ProError e1 = ProCmdActionAdd("UniversalCWS_PublishPDM",
        (uiCmdCmdActFn)OnPublishToPdmClicked,
        uiProe2ndImmediate,
        AccessAvailable,
        PRO_B_TRUE, PRO_B_TRUE, &cmdId);
    ulog << "ProCmdActionAdd=" << e1 << "\n";

    // Designate command so it appears under "Toolkit Commands" / Customize Ribbon
    ProError e2 = ProCmdDesignate(cmdId,
        "CWS_PUB_LABEL",
        "CWS_PUB_HELP",
        "CWS_PUB_HELP",
        L"usermsg.txt");
    ulog << "ProCmdDesignate=" << e2 << "\n";

    ProError e3 = ProMenubarmenuPushbuttonAdd("File", "UniversalCWS_PublishBtn",
        "CWS_PUB_LABEL",
        "CWS_PUB_HELP",
        NULL, PRO_B_TRUE, cmdId, L"usermsg.txt");
    ulog << "ProMenubarmenuPushbuttonAdd=" << e3 << "\n";

    ulog.close();
    return 0;
}

extern "C" void user_terminate() {}