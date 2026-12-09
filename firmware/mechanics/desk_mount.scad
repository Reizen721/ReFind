// ReFind | parametric FDM prototypes, mm. Defaults are example dimensions.
// Printed parts do not depend on a particular servo spline or PCB hole pattern.
part = "layout"; // [layout,camera_foot,camera_post,servo_pad,pointer,assembly]
$fn = 40;

/* [Fixed camera support] */
post_length = 176;             // foot socket to top of plate along the post
post_width = 30;
post_thickness = 5;
camera_pitch = 32;             // down from horizontal when board lies flush
camera_plate_width = 74;
camera_plate_height = 61;
camera_strap_span = 59;        // horizontal separation of strap slots
camera_strap_rows = 32;        // vertical separation of strap paths
strap_width = 4;               // slot width including clearance
socket_clearance = 0.35;       // allowance per side
camera_foot_width = 100;
camera_foot_depth = 70;
socket_height = 26;
lock_bolt_diameter = 3.5;

/* [Servo pad] */
servo_body_width = 24;         // dimension of the body in X; measure yours
servo_body_depth = 14;         // dimension of the body in Y; measure yours
servo_side_clearance = 1.0;
servo_foot_width = 65;
servo_foot_depth = 47;
servo_strap_spacing = 11;      // place straps clear of shaft and cable
plate_thickness = 5;

/* [Blunt pointer for original servo horn] */
pointer_length = 53;           // axis to tip center
pointer_thickness = 1.6;
pointer_tip_diameter = 6;
horn_center_clearance = 5;
horn_screw_diameter = 1.8;
horn_hole_start = 6;
horn_hole_end = 10;            // slotted hole measured along the original horn

eps = 0.05;
assert(camera_pitch >= 5 && camera_pitch <= 55);
assert(camera_strap_span + strap_width + 3 < camera_plate_width);
assert(camera_strap_rows + 16 < camera_plate_height);
assert(post_length > camera_plate_height + socket_height + 18);
assert(post_width + 20 < camera_foot_width && post_thickness >= 3);
assert(servo_body_width + 2*servo_side_clearance + 2*strap_width + 6 < servo_foot_width);
assert(servo_strap_spacing + 6 < servo_foot_depth && strap_width >= 2.0);
assert(servo_body_depth + 2*servo_side_clearance + 8 < servo_foot_depth);
assert(plate_thickness >= 3 && pointer_thickness >= 1.0);
assert(horn_hole_start > horn_center_clearance/2 + horn_screw_diameter/2 + 1);
assert(horn_hole_end >= horn_hole_start && horn_hole_end + 8 < pointer_length);
assert(pointer_tip_diameter >= 4 && horn_center_clearance <= 9);
assert(socket_clearance > 0 && socket_height > 16 && lock_bolt_diameter > 0);

module rounded_rect(w, d, r) {
    hull()
        for (x = [-w/2+r, w/2-r], y = [-d/2+r, d/2-r])
            translate([x,y]) circle(r=r);
}

// Overall length includes both rounded ends.
module slot2d(width, length) {
    hull()
        for (y = [-(length-width)/2, (length-width)/2])
            translate([0,y]) circle(d=width);
}

module mounting_holes(w, d) {
    for (x = [-w/2+7, w/2-7], y = [-d/2+7, d/2-7])
        translate([x,y]) circle(d=4);
}

module flat_base(w, d) {
    linear_extrude(plate_thickness)
        difference() {
            rounded_rect(w, d, 5);
            mounting_holes(w, d);
        }
}

module camera_post() {
    head_y = post_length-camera_plate_height/2;
    linear_extrude(post_thickness)
        difference() {
            union() {
                translate([-post_width/2,0]) square([post_width,post_length-camera_plate_height]);
                hull() {
                    translate([0,post_length-camera_plate_height-2]) rounded_rect(post_width,4,1);
                    translate([0,post_length-camera_plate_height+9]) rounded_rect(camera_plate_width,14,3);
                }
                translate([0,head_y+3]) rounded_rect(camera_plate_width,camera_plate_height-6,4);
            }
            translate([0,10]) circle(d=lock_bolt_diameter);
            for (x = [-camera_strap_span/2,camera_strap_span/2],
                 y = [head_y-camera_strap_rows/2,head_y+camera_strap_rows/2])
                translate([x,y]) slot2d(strap_width,13);
            // Pass a cable tie through the two slots as a strain relief.
            for (x = [-post_width/4, post_width/4])
                translate([x,post_length-camera_plate_height-15]) slot2d(strap_width,10);
        }
}

module socket_pose() {
    translate([0,0,plate_thickness-0.55])
        rotate([-camera_pitch,0,0]) children();
}

module camera_foot() {
    fit_w = post_width + 2*socket_clearance;
    fit_t = post_thickness + 2*socket_clearance;
    wall = 3.5;
    difference() {
        union() {
            flat_base(camera_foot_width,camera_foot_depth);
            socket_pose()
                translate([-(fit_w+2*wall)/2,-(fit_t+2*wall)/2,-0.25])
                    cube([fit_w+2*wall,fit_t+2*wall,socket_height+0.25]);
        }
        // Flat floor in the inclined socket, aligned with the post's cross bolt.
        socket_pose()
            translate([-fit_w/2,-fit_t/2,0]) cube([fit_w,fit_t,socket_height+5]);
        socket_pose()
            translate([0,0,10]) rotate([90,0,0]) cylinder(h=fit_t+2*wall+4,d=lock_bolt_diameter,center=true);
        // Keep the print bed planar, including larger customized socket angles.
        translate([-camera_foot_width/2,-camera_foot_depth/2,-15])
            cube([camera_foot_width,camera_foot_depth,15]);
    }
}

module servo_pad() {
    strap_x = servo_body_width/2 + servo_side_clearance + strap_width/2;
    stop_y = servo_body_depth/2 + servo_side_clearance + 1.5;
    difference() {
        union() {
            flat_base(servo_foot_width,servo_foot_depth);
            for (y = [-stop_y,stop_y])
                translate([-servo_body_width/2,y-1.5,plate_thickness-eps])
                    cube([servo_body_width,3,2+eps]);
        }
        for (y = [-servo_strap_spacing/2,servo_strap_spacing/2]) {
            for (x = [-strap_x,strap_x])
                translate([x,y,-eps]) linear_extrude(plate_thickness+2*eps)
                    slot2d(strap_width,5.5);
            translate([-strap_x-strap_width/2,y-3,-eps])
                cube([2*strap_x+strap_width,6,1.6+eps]);
        }
    }
}

module pointer() {
    linear_extrude(pointer_thickness)
        difference() {
            hull() {
                circle(d=15);
                translate([0,horn_hole_end]) circle(d=14);
                translate([0,pointer_length]) circle(d=pointer_tip_diameter);
            }
            circle(d=horn_center_clearance);
            hull()
                for (y = [horn_hole_start,horn_hole_end])
                    translate([0,y]) circle(d=horn_screw_diameter);
            // Side holes allow a thread loop to hold the pointer against the horn.
            for (x = [-4.5,4.5])
                translate([x,horn_hole_end]) circle(d=1.8);
        }
}

if (part == "camera_foot") camera_foot();
else if (part == "camera_post") camera_post();
else if (part == "servo_pad") servo_pad();
else if (part == "pointer") pointer();
else if (part == "assembly") {
    camera_foot();
    socket_pose() translate([0,post_thickness/2,0]) rotate([90,0,0]) camera_post();
    translate([90,25,0]) servo_pad();
    // The pointer is shown beside the pad here; shaft height depends on the servo.
    translate([135,25,0]) pointer();
} else if (part == "layout") {
    translate([40,4,0]) camera_post();
    translate([135,45,0]) camera_foot();
    translate([130,120,0]) servo_pad();
    translate([188,105,0]) pointer();
} else assert(false, "Unknown part name");
