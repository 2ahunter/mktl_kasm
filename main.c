#include <netdb.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <time.h>
#include <syslog.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <sys/mman.h>
#include <errno.h>
#include "filter.h"
#include "UDP_client.h"
#include "protocol.h"

#define	TRUE	(1==1)
#define	FALSE	(!TRUE)
#define BUFFER_SIZE 96
#define NSEC_PER_SEC 1000*1000*1000
#define MAX_CMD ((1<<15)- 1) // maximum command value to send to actuater
#define MIN_CMD -(1<<15) // minimum command value to send to actuater
#define CMD_SIZE 35 
#define MIN_PERIOD 500000 // minimum period in nanoseconds for sending commands
// #define TESTING

/********** Module level variables ***************************/
extern int UDP_fd; // file descriptor for the UDP socket, set by UDP_init()
uint8_t running = TRUE; // set flag to false to terminate the threads and exit the program
char ip_addr[80] = "128.114.22.99";
// char ip_addr[80] = "127.0.0.0";

char port[20] = "5001";
command_t cmd_data; // command data structure to hold the command values to send

int start = ZERO_CODE; // start command value
int end = ZERO_CODE; // end command value
int stride = 1; // command increment
int period = MIN_PERIOD; // period in nanoseconds for sending commands
// Unimplemented filtering of command values
enum {FILTER_0, FILTER_1, FILTER_2, FILTER_3, FILTER_4} filter_select; 
static const double no_filter_coefs[2] = {0,1.0};
const double *coefs = no_filter_coefs;
struct timespec start_time={0};

/********** functions ***************************************/
/**
 * @brief Normalize timer to account for seconds rollover
 * @param timespec_t ts Pointer to timespec structure to normalize
 */
static void normalize_timespec(struct timespec *ts) {
    while (ts->tv_nsec >= NSEC_PER_SEC) {
        ts->tv_sec += 1;
        ts->tv_nsec -= NSEC_PER_SEC;
    }
}

/**/

static void serialize_command(command_t *cmd, uint8_t *buffer) {
    int index = 0;
    buffer[index++] = cmd->version; // Protocol version

    uint32_t seconds= htonl(cmd->seconds); // Convert seconds to network byte order
    memcpy(&buffer[index], &seconds, sizeof(seconds)); // Copy seconds to buffer
    index += sizeof(seconds);

    uint32_t nanoseconds = htonl(cmd->nanoseconds); // Convert nanoseconds to network byte order
    memcpy(&buffer[index], &nanoseconds, sizeof(nanoseconds)); // Copy nanoseconds to buffer
    index += sizeof(nanoseconds);
    
    for (int i = 0; i < NUM_CHANNELS; i++) {
        buffer[index++] = cmd->frame[i].channel; // Channel index
        uint16_t data_net = htons(cmd->frame[i].data); // Convert data to network byte order
        memcpy(&buffer[index], &data_net, sizeof(data_net)); // Copy data to buffer
        index += sizeof(data_net);
    }
    buffer[index++] = cmd->end_1; // End byte 1
    buffer[index++] = cmd->end_2; // End byte 2
}




void * recv_UDP(void *data){
    (void)data; // unused parameter
    ssize_t nread;
    socklen_t peer_addrlen;
    struct sockaddr_storage peer_addr;
    char buf_data[BUFFER_SIZE]={0}; // buffer for UDP data
    int timeout_ms = 1; 
    const char *filename = "testing/UDP_client_test_data.csv";

    peer_addrlen = sizeof(peer_addr);
    // set up polling
    struct pollfd fds[1]; //monitor UDP for incoming data
    fds[0].fd = UDP_fd;
    fds[0].events = POLLIN; // look for new data
    int poll_ret = {0};

    /* datalogging of returns values */
    FILE *fp = fopen(filename, "w"); // open file for writing
    if (fp == NULL) {
        perror("Failed to open file");
        exit(EXIT_FAILURE);
    }

    while(running == TRUE){
        poll_ret = poll(fds, 1, timeout_ms);
        if(poll_ret < 0) exit(EXIT_FAILURE); // error
        if(poll_ret == 0) {
            syslog(LOG_WARNING, "UDP poll timeout after %d ms", timeout_ms);
        } else {
            // Receive data from the UDP socket
            nread = recvfrom(UDP_fd, buf_data, BUFFER_SIZE, 0,
                            (struct sockaddr *)&peer_addr, &peer_addrlen);
            if (nread == -1)
            {
                syslog(LOG_ERR, "Error receiving UDP data: %s\n", strerror(errno));
            }

            else {
                syslog(LOG_INFO, "Received %zd bytes", nread);
                buf_data[nread] = '\0'; // null-terminate the response
                fprintf(fp, "%s\r\n", buf_data); // write data to datalog
            }
        }
    }
    fclose(fp); // close the datalog file
    pthread_exit(NULL); // Return NULL to indicate thread completion

}

void * send_UDP(void *data){
    (void)data; // unused parameter
    int num_cmds = 1; // number of commands to send, default is 1
    struct timespec prd_tmr={0};
    struct timespec curr_tmr={0};
    struct timespec elapsed_time={0};
    long int delta_time_nsec = {0};
    int bytes_sent = {0};
    uint8_t buffer[CMD_SIZE] = {0}; // buffer for sending UDP data

    num_cmds = abs((end - start)/stride) + 1; // calculate number of commands to send
    if(end - start <0){
        stride = -stride; // if end is less than start, make stride negative
    }
    uint16_t cmd_val = start; 

    for(int i = 0; i < num_cmds; i++){

        clock_gettime(CLOCK_MONOTONIC, &prd_tmr); // get the current time for the period timer    

        // subtract the start time from the current time to get the elapsed time since the start of the program
        elapsed_time.tv_sec = prd_tmr.tv_sec - start_time.tv_sec;
        elapsed_time.tv_nsec = prd_tmr.tv_nsec - start_time.tv_nsec;
        // set the timestamp fields in the command data structure
        cmd_data.seconds = elapsed_time.tv_sec;
        cmd_data.nanoseconds = elapsed_time.tv_nsec;
        
        for(int k = 0; k < NUM_CHANNELS; k++){  // load the data into the frames
            cmd_data.frame[k].data = cmd_val;
        }

        serialize_command(&cmd_data, buffer);   // serialize the command data into a byte array for sending

        #ifdef TESTING
            printf("cmd: %d\n", cmd_val);
        #else
            bytes_sent = UDP_send_protocol(buffer, CMD_SIZE);   // send command buffer values 
        #endif


        // Calculate next wake-up time
        prd_tmr.tv_nsec += period; // Increment the period timer by the specified period
        normalize_timespec(&prd_tmr);
        // Get the current time for logging
        clock_gettime(CLOCK_MONOTONIC, &curr_tmr);
        // Compute the difference between current time and next period time
        delta_time_nsec = (prd_tmr.tv_sec - curr_tmr.tv_sec) * NSEC_PER_SEC +
                            (prd_tmr.tv_nsec - curr_tmr.tv_nsec);
        if (delta_time_nsec < 0) {
            syslog(LOG_ERR, "Missed deadline by %ld ns", -delta_time_nsec);
            // If we missed the deadline 
            // set period timer to current time plus one period
            prd_tmr.tv_sec = curr_tmr.tv_sec;
            prd_tmr.tv_nsec = curr_tmr.tv_nsec;
            prd_tmr.tv_nsec += period;
            normalize_timespec(&prd_tmr);
        }
        syslog(LOG_INFO, "Sleep until: %ld.%09ld", prd_tmr.tv_sec, prd_tmr.tv_nsec);
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &prd_tmr, NULL);

        cmd_val += stride; // increment the command value for the next step
    }
    running = FALSE; // set running to false to signal the recv thread to exit
    pthread_exit(NULL); // Return NULL to indicate thread completion
}

int main(int argc, char *argv[])
{
    clock_gettime(CLOCK_MONOTONIC, &start_time);
    int opt = {0}; // for getopt()

    /*  parse command line arguments*/
    while ((opt = getopt(argc, argv, "hi:p:b:e:s:t:")) != -1){
        switch(opt){
            case 'i':
                strcpy(ip_addr, optarg); 
                printf("set IP address to %s\n",ip_addr);
                break;
            case 'p':
                strcpy(port, optarg);
                printf("port set to %s\n", port);
                break;
            case 'b':
                start = atoi(optarg);
                if(start < MIN_CMD || start > MAX_CMD){
                    fprintf(stderr, "Starting command value must be between %d and %d\n", MIN_CMD, MAX_CMD);
                    exit(EXIT_FAILURE);
                }
                printf("start command set to %d\n", start);
                break;
            case 'e':
                end = atoi(optarg);
                if(end < MIN_CMD || end > MAX_CMD){
                    fprintf(stderr, "Ending command value must be between %d and %d\n", MIN_CMD, MAX_CMD);
                    exit(EXIT_FAILURE);
                }
                printf("end command set to %d\n", end);
                break;
            case 's':
                stride = atoi(optarg);
                if (stride <= 0) {
                    fprintf(stderr, "Step size must be a positive integer.\n");
                    exit(EXIT_FAILURE);
                }
                printf("step size set to %d\n", stride);
                break;
            case 't':
                period = atoi(optarg);
                if (period < MIN_PERIOD) {
                    fprintf(stderr, "Period must be a positive integer >= 500,000.\n");
                    exit(EXIT_FAILURE);
                }
                printf("period set to %d nanoseconds\n", period);
                break;

            case 'h':
                printf("Usage: %s -i ip_addr -p port [-b start] [-e end] [-s stride] [-t period] \n", argv[0]);
                exit(EXIT_FAILURE);
                break;
            default:
                printf("Usage: %s -i ip_addr -p port [-b start] [-e end] [-s stride] [-t period] \n", argv[0]);
                exit(EXIT_FAILURE);
                break;
        }
    }

    /*  open syslog for logging */
    openlog(NULL, LOG_PID, LOG_LOCAL6); // Open syslog for logging
    int mask = LOG_MASK(LOG_INFO) | LOG_MASK(LOG_ERR) | LOG_MASK(LOG_NOTICE);
    setlogmask(mask);

    /*  initialize UDP socket */
    UDP_fd = UDP_init(ip_addr, port);

    if(UDP_fd<0){
        syslog(LOG_ERR, "Failed to get socket descriptor");
        exit(EXIT_FAILURE);
    } else {
        syslog(LOG_INFO, "UDP client initialized with socket descriptor %d", UDP_fd);
    }

    /* initialize the command data channel fields */
    cmd_data.version = PROTOCOL_VERSION;
    for (int i = 0; i < NUM_CHANNELS; i++){
        cmd_data.frame[i].channel= i + CHANNEL_0; // actuator channel index
    }
    cmd_data.end_1 = PROTOCOL_END_1;
    cmd_data.end_2 = PROTOCOL_END_2;

    /* start UDP listener thread */
    pthread_t udp_recv_thread;
    if(pthread_create(&udp_recv_thread, NULL, recv_UDP, NULL) != 0){
        syslog(LOG_ERR, "Failed to create UDP listener thread: %s", strerror(errno));
        exit(EXIT_FAILURE);
    }
    /* start UDP send thread */
    pthread_t udp_send_thread;
    if(pthread_create(&udp_send_thread, NULL, send_UDP, NULL) != 0){
        syslog(LOG_ERR, "Failed to create UDP send thread: %s", strerror(errno));
        exit(EXIT_FAILURE);
    }

    pthread_join(udp_recv_thread, NULL);
    pthread_join(udp_send_thread, NULL);
    syslog(LOG_INFO, "UDP client exiting");
    printf("UDP client exiting\n");

    exit(EXIT_SUCCESS);
}