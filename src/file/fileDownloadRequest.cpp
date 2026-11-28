//
// Created by Víctor Jiménez Rugama on 12/31/21.
//
#include "../../include/file/fileDownloadRequest.h"
#include "../../include/base.h"
#include "../../include/utils/logger.h"
#include "../../include/file/fileManager.h"
#include "../../include/file/download.h"
#include "../../include/utils/notifi.h"

#include <orbis/Http.h>
#include <sstream>
#include <regex>
#include <unistd.h>
#include <thread>
#include <algorithm>

const char * fileDownloadRequest::eoh = "\r\n\r\n";

int fileDownloadRequest::skipSslCallback(int libsslId, unsigned int verifyErr, void * const sslCert[], int certNum, void *userArg) {
    //LOG << "sslCtx= " << libsslId << " " <<verifyErr;
    return HTTP_SUCCESS;
}


int fileDownloadRequest::libhttpCtxId = -1;
std::mutex fileDownloadRequest::httpMutex;
void fileDownloadRequest::setLibhttpCtxId(int libhttpCtxId) {
    fileDownloadRequest::libhttpCtxId = libhttpCtxId;
}

int fileDownloadRequest::getLibhttpCtxId() {
    return libhttpCtxId;
}
fileDownloadRequest::fileDownloadRequest(const char * sourceURL, const char * destinationPath, uint64_t startByte, uint64_t fileSize) {
    this->sourceURL = encodeURL(std::string(sourceURL));
    this->destinationPath = destinationPath;
    this->lastCheckpointTime = std::chrono::high_resolution_clock::now();
    this->lastCheckPointBytes = startByte;
    this->averageSpeed = 0;

    requestID = -69;
    connectionID = -69;
    templateID =-69;
    lastHttpStatusCode = 0;

    downloadedBytes = startByte;
    fileSizeBytes = fileSize;
    if(downloadedBytes==0 && fileExists(destinationPath))
        if(removeFile(destinationPath) <0)
            LOG << "Could not delete file at: " << destinationPath;

    fileSizeMB = fileSize /ONE_MB;

    failed = false;
    downloading = false;
    finished = false;
    paused = false;
    parallelWorkers = 1; // Stability profile: one HTTP connection at a time.
}

double fileDownloadRequest::getDownloadedPercent() {
    return ((long double)downloadedBytes/(long double)fileSizeBytes) * 100;
}

double fileDownloadRequest::getDownloadedInMb() const {
    return downloadedBytes / ONE_MB;
}

double fileDownloadRequest::getTotalSizeInMb() const {
    return fileSizeMB;
}


bool fileDownloadRequest::hasFailed() const {
    return failed;
}

bool fileDownloadRequest::isDownloading() const {
    return downloading;
}

bool fileDownloadRequest::hasFinished() const {
    return finished;
}

void fileDownloadRequest::setSpeedMode(unsigned int workers) {
    if (workers != 1 && workers != 2 && workers != 4)
        workers = 2;
    parallelWorkers.store(workers);
}

unsigned int fileDownloadRequest::getSpeedMode() const {
    return parallelWorkers.load();
}

const char * fileDownloadRequest::getSpeedModeLabel() const {
    switch (parallelWorkers.load()) {
        case 1: return "Lenta (1 conexion)";
        case 4: return "Rapida (4 conexiones)";
        case 2:
        default: return "Media (2 conexiones)";
    }
}

int fileDownloadRequest::downloadError(const char *message) {
    LOG << message;
    // Keep the partial file: a later retry/resume can continue from downloadedBytes.
    failed = true;
    downloading = false;
    finished = false;
    termRequest();
    return -1;
}

int fileDownloadRequest::downloadError(const char *message, int statusCode) {
    std::stringstream errorCode;
    errorCode << "ErrorCode: " << std::hex << statusCode << std::endl;
    std::string errMessage = message;
    errMessage+=errorCode.str();
    return downloadError(errMessage.c_str());
}

int fileDownloadRequest::initDownload(download * download) {
    // Hold the shared HTTP context for the complete request lifecycle.
    std::unique_lock<std::mutex> httpLock(httpMutex);
    int ret = -1;
    LOG << "HTTP download begin url=" << sourceURL << " destination=" << destinationPath
        << " resume=" << downloadedBytes.load() << " context=" << libhttpCtxId;
    if(!verifyURL(sourceURL.c_str(),true)){
        std::string message = "INVALID URL AT ";
        message+=sourceURL;
        ret = downloadError(message.c_str());
        goto err;
    } else if(downloading) {
        ret = downloadError("ALREADY DOWNLOADING");
        goto err;
    }else if(finished) {
        ret = downloadError("ALREADY FINISHED DOWNLOADING");
        goto err;
    }else if(libhttpCtxId < 0){
        if (download != nullptr)
            download->setFailed(true);
        ret = downloadError("ERROR: Http context is invalid");
        goto err;
    }

    paused = false;
    for (int attempt = 0; attempt < 3 && !paused; ++attempt) {
        failed = false;
        lastHttpStatusCode = 0;
        termRequest();

        ret = initRequest();
        if (ret == 0 && fileSizeBytes == 0)
            ret = parseFileSize();

        if (ret == 0) {
            downloading = true;
            // Keep the entire transfer on one request until real-console stability is confirmed.
            LOG << "HTTP response ready status=" << lastHttpStatusCode
                << " totalBytes=" << fileSizeBytes << "; using single stream";
            ret = downloadLoop();
        }

        if (ret == 0)
            break;

        termRequest();
        downloading = false;

        // Do not hammer rate-limited or authorization-failed hosts.
        const bool retryable =
            lastHttpStatusCode == 0 ||
            lastHttpStatusCode == 200 || lastHttpStatusCode == 206 ||
            lastHttpStatusCode == 408 || lastHttpStatusCode == 425 ||
            lastHttpStatusCode == 500 || lastHttpStatusCode == 502 ||
            lastHttpStatusCode == 503 || lastHttpStatusCode == 504;

        if (!retryable || attempt == 2 || paused)
            break;

        LOG << "Temporary download failure; retry " << (attempt + 1) << "/2";
        usleep((attempt + 1) * 1000000);
    }

    if (ret < 0) {
        failed = true;
        downloading = false;
        finished = false;
        if (download != nullptr)
            download->setFailed(true);
    } else if (!paused && fileSizeBytes == downloadedBytes) {
        finished = true;
        if (download != nullptr) {
            download->setFinished();
            download->setFailed(false);
        }
    }

    err:
    termRequest();
    LOG << "HTTP download end result=" << ret << " downloaded=" << downloadedBytes.load()
        << " total=" << fileSizeBytes << " failed=" << failed << " finished=" << finished;
    return ret;
}
void fileDownloadRequest::pauseDownload() {
    paused = true;
}

//TODO IF SSL OUT OF MEMORY 0x809517d5 retry ?
int fileDownloadRequest::initRequest() {
    lastHttpStatusCode = 0;
    const char * src = sourceURL.c_str();
    std::string byteRange = "bytes="+ std::to_string(downloadedBytes)+"-";

    LOG << "HTTP initRequest create template context=" << libhttpCtxId << " url=" << src;
    int statusCode = sceHttpCreateTemplate(libhttpCtxId, USER_AGENT, ORBIS_HTTP_VERSION_1_1, 1);
    LOG << "HTTP create template result=" << statusCode;
    if (statusCode < 0)
        return downloadError("Error on sceHttpCreateTemplate()", statusCode);

    templateID = statusCode;

    statusCode = sceHttpsSetSslCallback(templateID, skipSslCallback, NULL);
    LOG << "HTTP set SSL callback template=" << templateID << " result=" << statusCode;
    if (statusCode < 0) {
        return downloadError("sceHttpsSetSslCallback() Code:", statusCode);
    }

    sceHttpsDisableOption(templateID, 0x01);
    statusCode = sceHttpCreateConnectionWithURL(templateID, src, HTTP_SUCCESS);
    LOG << "HTTP create connection template=" << templateID << " result=" << statusCode;
    if (statusCode < 0)
        return downloadError("Error on sceHttpCreateConnectionWithURL()", statusCode);

    connectionID = statusCode;

    requestID = sceHttpCreateRequestWithURL(connectionID, ORBIS_METHOD_GET, src, 0);
    LOG << "HTTP create request connection=" << connectionID << " result=" << requestID;
    if (requestID < 0)
        return downloadError("Error on sceHttpCreateRequestWithURL()", statusCode);


    statusCode = sceHttpAddRequestHeader(requestID,"Range",byteRange.c_str(),0);
    LOG << "HTTP add Range header request=" << requestID << " range=" << byteRange << " result=" << statusCode;

    statusCode = sceHttpSendRequest(requestID, nullptr, 0);
    LOG << "HTTP send request id=" << requestID << " result=" << statusCode;
    if (statusCode < 0) {
        return downloadError("Error on sceHttpSendRequest()", statusCode);
    }

    int ret = sceHttpGetStatusCode(requestID, &statusCode);
    LOG << "HTTP get status request=" << requestID << " result=" << ret << " status=" << statusCode;
    if (ret >= 0)
        lastHttpStatusCode = statusCode;
    if (ret < 0 || (statusCode != 200 && statusCode != 206)) {
        if(statusCode == 404)
            return downloadError("404 ERROR NOT FOUND");
        else
            return downloadError("UNKNOWN HTTP ERROR", statusCode);
    }
    if (statusCode == 200 && downloadedBytes > 0) {
        // The host ignored Range. Restart cleanly instead of appending a full
        // response to an existing partial file.
        removeFile(destinationPath.c_str());
        downloadedBytes = 0;
        return downloadError("Server ignored Range; restarting from byte zero", statusCode);
    }
    return 0;
}


int fileDownloadRequest::termRequest() {
    if(requestID!=-69) {
        sceHttpDeleteRequest(requestID);
        requestID = -69;
    }
    if(connectionID!=-69) {
        sceHttpDeleteConnection(connectionID);
        connectionID=-69;
    }
    if(templateID!=-69) {
        sceHttpDeleteTemplate(templateID);
        templateID=-69;
    }
    return 0;
}

int fileDownloadRequest::downloadBytes(const char * rawURL, uint8_t * data, uint64_t startByte, uint64_t endByte) {
    std::string rawURLStr = std::string(rawURL);
    rawURLStr = encodeURL(rawURLStr);
    const char * url = rawURLStr.c_str();
    if(startByte > endByte) {
        LOG << "ERROR STARTBYTE>ENDBYTE";
        return -1;
    } else if(startByte == endByte) {
        return 0;
    } else if(!verifyURL(url,true)) {
        LOG << "INVALID URL " << url;
        return -2;
    }
    // All SceHttp calls and handle cleanup share one process-wide context.
    std::unique_lock<std::mutex> httpLock(httpMutex);
    std::string diagnosticURL = rawURLStr.substr(0, rawURLStr.find_first_of("?#"));
    LOG << "HTTP range begin url=" << diagnosticURL << " bytes=" << startByte << "-" << endByte
        << " length=" << (endByte - startByte) << " context=" << libhttpCtxId;
    int ret, statusCode, tempID, connID=-69, reqID=-69;
    uint64_t sizeBytes = endByte-startByte, dldBytes = 0;
    int64_t read = 1;
    std::string byteRange;
    std::stringstream errorStream;

    tempID = sceHttpCreateTemplate(libhttpCtxId, USER_AGENT, ORBIS_HTTP_VERSION_1_1, HTTP_SUCCESS);
    LOG << "HTTP range create template result=" << tempID;
    if (tempID < 0) {
        errorStream << "StatusCode: " << std::hex << tempID << std::endl;
        LOG << "ERROR WHEN CREATING TEMPLATE"  << errorStream.str();
        ret = -1;
        goto err;
    }

    ret = sceHttpsSetSslCallback(tempID, skipSslCallback, NULL);
    LOG << "HTTP range set SSL callback template=" << tempID << " result=" << ret;
    if (ret < 0) {
        errorStream << "StatusCode: " << std::hex << ret << std::endl;
        LOG << "sceHttpsSetSslCallback() " << errorStream.str();
        ret = -1;
        goto err;
    }

    connID = sceHttpCreateConnectionWithURL(tempID, url, HTTP_SUCCESS);
    LOG << "HTTP range create connection template=" << tempID << " result=" << connID;
    if (connID < 0){
        LOG << "Failed when creating CONNECTION " << url;
        ret = -1;
        goto err;
    }

    reqID = sceHttpCreateRequestWithURL(connID, ORBIS_METHOD_GET, url, 0);
    LOG << "HTTP range create request connection=" << connID << " result=" << reqID;
    if (reqID < 0) {
        LOG << "Failed when creating request " << url;
        ret = -1;
        goto err;
    }

    // Public callers pass an exclusive end offset; HTTP Range uses an inclusive end.
    byteRange = "bytes=" + std::to_string(startByte) + "-" + std::to_string(endByte - 1);
    ret = sceHttpAddRequestHeader(reqID,"Range",byteRange.c_str(),0);
    LOG << "HTTP range add header request=" << reqID << " value=" << byteRange << " result=" << ret;
    statusCode = sceHttpSendRequest(reqID, nullptr, 0);
    LOG << "HTTP range send request id=" << reqID << " result=" << statusCode;

    if (statusCode < 0) {
        LOG << "URL IS " << url;
        errorStream << "StatusCode: " << std::hex << statusCode << std::endl;
        LOG << "Failed when sending request" << errorStream.str();
        ret = -1;
        goto err;
    }

    ret = sceHttpGetStatusCode(reqID, &statusCode);
    LOG << "HTTP range get status request=" << reqID << " result=" << ret << " status=" << statusCode;
    if (ret < 0 || (statusCode != 200 && statusCode != 206) ||
        (startByte > 0 && statusCode != 206)) {
        if(ret<0){
            errorStream << "StatusCode: " << std::hex << statusCode << std::endl;
            LOG << "ERROR WITH CODE" << errorStream.str();
        } else {
            LOG << "ERROR WITH CODE: " << statusCode;
            if (statusCode == 404)
                LOG << "ERROR 404, FILE NOT FOUND AT " << url;
        }
        ret = -1;
        goto err;
    }

    char buffer[64 * 1024];

    while (dldBytes < sizeBytes && read > 0) {
        read = sceHttpReadData(reqID, &buffer[0], sizeof(buffer));
        if (read < 0) {
            LOG << "READ ERROR";
            ret = -1;
            goto err;
        }
        uint64_t left = sizeBytes-dldBytes;
        uint64_t received = static_cast<uint64_t>(read);
        uint64_t toCopy = received < left ? received : left;
        if (toCopy > 0) {
            memcpy(&data[dldBytes], &buffer[0], toCopy);
            dldBytes += toCopy;
        }
    }

    if(read < 0 || dldBytes != sizeBytes) {
        LOG << "READ ERROR OR INCOMPLETE RANGE: " << dldBytes << "/" << sizeBytes;
        ret = -1;
    } else
        ret = 0;
    err:
    if(reqID!=-69) { int cleanup = sceHttpDeleteRequest(reqID); LOG << "HTTP cleanup request=" << reqID << " result=" << cleanup; }
    if(connID!=-69) { int cleanup = sceHttpDeleteConnection(connID); LOG << "HTTP cleanup connection=" << connID << " result=" << cleanup; }
    if(tempID!=-69) { int cleanup = sceHttpDeleteTemplate(tempID); LOG << "HTTP cleanup template=" << tempID << " result=" << cleanup; }
    LOG << "HTTP range end result=" << ret << " received=" << dldBytes << "/" << sizeBytes;
    return ret;
}

int fileDownloadRequest::downloadParallel() {
    const unsigned int workerCount = parallelWorkers.load();
    if (fileSizeBytes < 16 * ONE_MB || downloadedBytes != 0)
        return -1;

    std::vector<std::string> partPaths(workerCount);
    std::vector<std::thread> workers;
    std::atomic<bool> success(true);
    const uint64_t segmentSize = (fileSizeBytes + workerCount - 1) / workerCount;

    for (unsigned int worker = 0; worker < workerCount; ++worker) {
        partPaths[worker] = destinationPath + ".range" + std::to_string(worker);
        removeFile(partPaths[worker].c_str());
        const uint64_t segmentStart = segmentSize * worker;
        const uint64_t segmentEnd = std::min(fileSizeBytes, segmentStart + segmentSize);
        if (segmentStart >= segmentEnd) continue;

        workers.emplace_back([this, worker, segmentStart, segmentEnd, &partPaths, &success]() {
            std::ofstream part(partPaths[worker], std::ios::binary | std::ios::trunc);
            if (!part.good()) {
                success.store(false);
                return;
            }

            std::vector<uint8_t> buffer(static_cast<size_t>(4 * ONE_MB));
            uint64_t offset = segmentStart;
            while (offset < segmentEnd && success.load() && !paused) {
                const uint64_t end = std::min(segmentEnd, offset + static_cast<uint64_t>(buffer.size()));
                const uint64_t bytes = end - offset;
                if (downloadBytes(sourceURL.c_str(), buffer.data(), offset, end) < 0) {
                    success.store(false);
                    break;
                }
                part.write(reinterpret_cast<const char *>(buffer.data()), static_cast<std::streamsize>(bytes));
                if (!part.good()) {
                    success.store(false);
                    break;
                }
                downloadedBytes.fetch_add(bytes);
                offset = end;
            }
            part.close();
            if (!success.load() || paused)
                removeFile(partPaths[worker].c_str());
        });
    }

    for (auto &worker : workers)
        if (worker.joinable()) worker.join();

    if (paused) {
        for (const auto &path : partPaths) removeFile(path.c_str());
        downloadedBytes = 0;
        downloading = false;
        return 0;
    }
    if (!success.load() || downloadedBytes.load() != fileSizeBytes) {
        for (const auto &path : partPaths) removeFile(path.c_str());
        downloadedBytes = 0;
        LOG << "Parallel ranges unavailable or incomplete; falling back to single connection";
        return -1;
    }

    std::ofstream output(destinationPath, std::ios::binary | std::ios::trunc);
    if (!output.good()) {
        for (const auto &path : partPaths) removeFile(path.c_str());
        removeFile(destinationPath.c_str());
        downloadedBytes = 0;
        return -1;
    }

    char mergeBuffer[64 * 1024];
    for (const auto &path : partPaths) {
        std::ifstream part(path, std::ios::binary);
        if (!part.good()) {
            success.store(false);
            break;
        }
        while (part.good()) {
            part.read(mergeBuffer, sizeof(mergeBuffer));
            const std::streamsize count = part.gcount();
            if (count > 0) output.write(mergeBuffer, count);
            if (!output.good()) {
                success.store(false);
                break;
            }
        }
        part.close();
        if (!success.load()) break;
    }
    output.close();

    for (const auto &path : partPaths) removeFile(path.c_str());
    if (!success.load() || getFileSize(destinationPath.c_str()) != fileSizeBytes) {
        removeFile(destinationPath.c_str());
        downloadedBytes = 0;
        return -1;
    }

    downloading = false;
    LOG << "Parallel download completed with " << workers.size() << " range workers";
    return 0;
}

int fileDownloadRequest::parseFileSize() {
    int contentLengthType, ret;
    ret = sceHttpGetResponseContentLength(requestID, &contentLengthType, &fileSizeBytes);
    LOG << "HTTP content length request=" << requestID << " result=" << ret << " type=" << contentLengthType << " bytes=" << fileSizeBytes;
    if (ret < 0)
        return downloadError("Error on sceHttpGetContentLength()",ret);

    fileSizeMB = fileSizeBytes/ONE_MB;
    return 0;
}

int fileDownloadRequest::downloadLoop() {
    std::ofstream out;
    out.open(destinationPath, std::ios::binary | std::ios::app);
    if(out.fail())
        return downloadError("File could not be opened");
    LOG << "HTTP body read begin request=" << requestID << " path=" << destinationPath
        << " expected=" << fileSizeBytes << " resumeAt=" << downloadedBytes.load();

    this->lastCheckpointTime = std::chrono::high_resolution_clock::now();
    lastCheckPointBytes = downloadedBytes;
    char buffer[64 * 1024];
    int64_t read = sceHttpReadData(requestID, buffer, sizeof(buffer));
    LOG << "HTTP first body read request=" << requestID << " bytes=" << read;
    uint64_t data_offset = 0;
    uint64_t nextLogBytes = downloadedBytes + 8 * ONE_MB;
    if (read < 0) {
        out.close();
        return downloadError("HTTP read failed before download body");
    }
    auto it = std::search(buffer, buffer + read, eoh, eoh + 4);
    if (it != buffer + read)
        data_offset = static_cast<uint64_t>(it - buffer) + 4;

    while (downloadedBytes < fileSizeBytes && read > 0 && !paused) {
        const uint64_t payloadBytes = static_cast<uint64_t>(read) > data_offset
            ? static_cast<uint64_t>(read) - data_offset : 0;
        const uint64_t remaining = fileSizeBytes - downloadedBytes;
        const uint64_t toWrite = payloadBytes < remaining ? payloadBytes : remaining;
        if (toWrite > 0) {
            out.write(buffer + data_offset, static_cast<std::streamsize>(toWrite));
            if (!out.good()) {
                out.close();
                return downloadError("Disk write failed");
            }
            downloadedBytes += toWrite;
            if (downloadedBytes >= nextLogBytes) {
                LOG << "HTTP body progress bytes=" << downloadedBytes.load() << "/" << fileSizeBytes;
                nextLogBytes = downloadedBytes + 8 * ONE_MB;
            }
        }
        data_offset = 0;
        read = sceHttpReadData(requestID, buffer, sizeof(buffer));
        if (read < 0) {
            out.close();
            return downloadError("HTTP read failed during download");
        }
    }

    out.close();
    if(paused) {
        downloading=false;
        finished = downloadedBytes == fileSizeBytes;
    } else if(downloadedBytes != fileSizeBytes) {
        return downloadError("There was an error when downloading the file.");
    } else {
        downloading = false;
        finished = true;
    }
    LOG << "HTTP body read end downloaded=" << downloadedBytes.load() << "/" << fileSizeBytes
        << " paused=" << paused.load() << " finished=" << finished;

    return 0;
}

bool fileDownloadRequest::verifyURL(const char *url, bool isEncoded) {
    std::string rawURL = isEncoded ? url : encodeURL(std::string(url));
    return std::regex_match(rawURL, getUrlRegex());
}

std::regex fileDownloadRequest::getUrlRegex() {
    return std::regex(R"(^https?:\/\/(.+\..{2,10}|localhost|(?:\d{1,3}\.){3}\d{1,3})\/?.*?$)");
}

std::string fileDownloadRequest::encodeURL(const std::string & url) {
        int index = 0;
        int countForSlash = 0;
        int thirdForSlash = -1;
        for(auto character : url){
            index++;
            if(character == '/'){
                countForSlash++;
                if(countForSlash==3) {
                    thirdForSlash = index;
                    break;
                }
            }
        }
        if(url.size() <= thirdForSlash)
            return url;

        std::string base = url.substr(0,thirdForSlash);
        std::string path = url.substr(thirdForSlash);

        std::stringstream escaped;
        escaped.fill('0');
        escaped << std::hex;
        escaped << base;

        for (std::string::const_iterator i = path.begin(), n = path.end(); i != n; ++i) {
            std::string::value_type c = (*i);

            // Keep alphanumeric and other accepted characters intact
            if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~' || c=='/') {
                escaped << c;
                continue;
            }

            // Any other characters are percent-encoded
            escaped << std::uppercase;
            escaped << '%' << std::setw(2) << int((unsigned char) c);
            escaped << std::nouppercase;
        }
        return escaped.str();
}

double fileDownloadRequest::getDownloadSpeedInMB() {
    auto now = std::chrono::high_resolution_clock::now();
    auto duration = std::chrono::duration_cast<std::chrono::microseconds>(now - lastCheckpointTime);
    if(duration.count() == 0)
        return averageSpeed;
    uint64_t currBytes = downloadedBytes;
    uint64_t dwnld = currBytes - lastCheckPointBytes;
    auto downloadSpeed = (double)((long double) dwnld / (long double) duration.count());
    lastCheckpointTime = now;
    lastCheckPointBytes = currBytes;
    averageSpeed = averageSpeed == 0? downloadSpeed : DOWNLOAD_SPEED_SMOOTHING_FACTOR * downloadSpeed + (1-DOWNLOAD_SPEED_SMOOTHING_FACTOR) * averageSpeed;
    return averageSpeed;
}

double fileDownloadRequest::getTimeLeftInMinutes() const {
    auto MBLeft = (double)((double)(fileSizeBytes-downloadedBytes)/(uint64_t) (ONE_MB));
    return MBLeft/(averageSpeed*60);
}

bool fileDownloadRequest::requestRunning() {
    return requestID!=-69 || connectionID!=-69 || templateID!=-69;
}


